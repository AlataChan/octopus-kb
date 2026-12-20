"""Trial F3 RED-first tests: auto language detection for CLI, Python, and MCP ingest."""

from __future__ import annotations

import base64
from pathlib import Path
import sys
import types

import pytest

from octopus_kb_compound import cli, ingest, migrate
from octopus_kb_compound.frontmatter import parse_document

_PNG_1X1_B64 = base64.b64encode(
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
).decode("ascii")


def _seed_vault(tmp_path: Path) -> Path:
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / "raw").mkdir(parents=True)
    return vault


def _install_fake_markitdown(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    fake_mod = types.ModuleType("markitdown")

    class FakeStreamInfo:
        def __init__(self, *, extension=None, filename=None, **_kw):
            self.extension = extension
            self.filename = filename

    class FakeMarkItDown:
        def convert_stream(self, stream, *, stream_info=None, **kwargs):
            stream.read()
            return types.SimpleNamespace(text_content=text)

    fake_mod.MarkItDown = FakeMarkItDown
    fake_mod.StreamInfo = FakeStreamInfo
    monkeypatch.setitem(sys.modules, "markitdown", fake_mod)


@pytest.mark.parametrize(
    "case_name,body,expected_lang",
    [
        ("english", "# Attention Is All You Need\n\nTransformers rely on self-attention mechanisms.\n", "en"),
        ("chinese", "# 知识库架构\n\n这是一个用于整理中文技术资料与研究笔记的知识库工具。\n", "zh"),
        ("mixed_zh_majority", "# 检索增强生成\n\n使用 RAG 构建中文知识库并验证检索召回率与准确率。\n", "zh"),
        ("mixed_en_majority", "# RAG Overview\n\nThis English guide explains retrieval augmented generation with 简介.\n", "en"),
        ("empty", "", "en"),
    ],
)
def test_f3_cli_ingest_file_auto_detects_lang(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, case_name: str, body: str, expected_lang: str
):
    vault = _seed_vault(tmp_path)
    src = tmp_path / f"{case_name}.pdf"
    src.write_bytes(b"%PDF-1.4 synthetic\n")
    _install_fake_markitdown(monkeypatch, body)

    rc = cli.main(["ingest-file", str(src), "--vault", str(vault)])
    captured = capsys.readouterr()
    assert rc == 0, captured.err

    out_md = Path(captured.out.splitlines()[0].strip())
    fm, _ = parse_document(out_md.read_text(encoding="utf-8"), strict=True)
    assert fm["lang"] == expected_lang
    assert fm["lang"] == migrate._detect_lang(body)


@pytest.mark.parametrize(
    "case_name,body,expected_lang",
    [
        ("english", "# Scaling Laws\n\nEmpirical scaling laws for language models.\n", "en"),
        ("chinese", "# 向量检索原理\n\n本文介绍基于语义向量的文档检索与重排序方法。\n", "zh"),
        ("mixed_zh_majority", "# 系统设计\n\n系统采用 LLM 处理本地笔记并输出结构化目录。\n", "zh"),
        ("mixed_en_majority", "# System Design\n\nThe local pipeline transforms notes into structured wiki pages 示例.\n", "en"),
        ("empty", "", "en"),
    ],
)
def test_f3_cli_ingest_url_auto_detects_lang(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, case_name: str, body: str, expected_lang: str
):
    vault = _seed_vault(tmp_path)

    def fake_fetch(url: str, *, timeout: int = 30):
        return (
            body,
            {
                "title": f"Page {case_name}",
                "source_url": url,
                "ingest_method": "jina-reader",
                "fetched_at": "2026-12-19T10:00:00+00:00",
            },
        )

    monkeypatch.setattr(ingest, "fetch_url_as_markdown", fake_fetch)

    rc = cli.main(["ingest-url", f"https://example.com/{case_name}", "--vault", str(vault)])
    captured = capsys.readouterr()
    assert rc == 0, captured.err

    out_md = Path(captured.out.strip())
    fm, _ = parse_document(out_md.read_text(encoding="utf-8"), strict=True)
    assert fm["lang"] == expected_lang
    assert fm["lang"] == migrate._detect_lang(body)


@pytest.mark.parametrize(
    "body,explicit_lang",
    [
        ("# English Paper\n\nPlain English content.\n", "zh"),
        ("# 中文论文\n\n这是纯中文内容，测试显式语言覆盖。\n", "en"),
        ("# English Paper\n\nPlain English content.\n", "ja"),
    ],
)
def test_f3_explicit_lang_always_wins_for_both_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, body: str, explicit_lang: str
):
    vault = _seed_vault(tmp_path)
    src = tmp_path / "doc.pdf"
    src.write_bytes(b"%PDF-1.4 explicit\n")
    _install_fake_markitdown(monkeypatch, body)

    rc_file = cli.main(["ingest-file", str(src), "--vault", str(vault), "--lang", explicit_lang])
    out_file = capsys.readouterr()
    assert rc_file == 0, out_file.err
    fm_file, _ = parse_document(Path(out_file.out.splitlines()[0].strip()).read_text(encoding="utf-8"), strict=True)
    assert fm_file["lang"] == explicit_lang

    monkeypatch.setattr(
        ingest,
        "fetch_url_as_markdown",
        lambda url, *, timeout=30: (
            body,
            {
                "title": "URL Explicit",
                "source_url": url,
                "ingest_method": "jina-reader",
                "fetched_at": "2026-12-19T10:00:00+00:00",
            },
        ),
    )
    rc_url = cli.main(["ingest-url", "https://example.com/explicit", "--vault", str(vault), "--lang", explicit_lang])
    out_url = capsys.readouterr()
    assert rc_url == 0, out_url.err
    fm_url, _ = parse_document(Path(out_url.out.strip()).read_text(encoding="utf-8"), strict=True)
    assert fm_url["lang"] == explicit_lang


def test_f3_python_functions_default_to_none_detect_and_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    vault = _seed_vault(tmp_path)

    en_page = ingest.generate_raw_page(
        "# English Body\n\nPure English prose here.\n",
        {"title": "English Body", "ingest_method": "test"},
        vault / "raw",
        vault=vault,
    )
    fm_en, _ = parse_document(en_page.read_text(encoding="utf-8"), strict=True)
    assert fm_en["lang"] == "en"

    zh_override = ingest.generate_raw_page(
        "# English Body\n\nPure English prose here.\n",
        {"title": "English Forced ZH", "ingest_method": "test"},
        vault / "raw",
        lang="zh",
        vault=vault,
    )
    fm_zh, _ = parse_document(zh_override.read_text(encoding="utf-8"), strict=True)
    assert fm_zh["lang"] == "zh"

    src = tmp_path / "sample.pdf"
    src.write_bytes(b"%PDF-1.4 py api\n")
    _install_fake_markitdown(monkeypatch, "# Python API\n\nEnglish text detected automatically.\n")
    res_auto = ingest.ingest_file(src, vault)
    fm_auto, _ = parse_document(res_auto.path.read_text(encoding="utf-8"), strict=True)
    assert fm_auto["lang"] == "en"

    res_explicit = ingest.ingest_file(src, vault, lang="zh")
    fm_exp, _ = parse_document(res_explicit.path.read_text(encoding="utf-8"), strict=True)
    assert fm_exp["lang"] == "zh"


def test_f3_mcp_default_ingest_changes_only_golden_lang(tmp_path: Path):
    from octopus_kb_mcp import tools
    from tests.test_phase1c_s0_goldens import FIXTURE, INGEST_MARKDOWN

    vault = _seed_vault(tmp_path)
    result = tools.ingest(vault, INGEST_MARKDOWN, title="Golden Source", tags=["golden"])
    pinned = (FIXTURE / "ingest-bytes.bin").read_bytes()
    assert migrate._detect_lang(INGEST_MARKDOWN) == "en"
    assert (vault / result["path"]).read_bytes() == pinned.replace(b"\nlang: zh\n", b"\nlang: en\n", 1)


def test_f3_mcp_ingest_override_changes_only_lang(tmp_path: Path):
    from octopus_kb_mcp import tools

    vault = _seed_vault(tmp_path)
    markdown = "# English Paper\n\nPlain English content.\n"
    auto = tools.ingest(vault, markdown)
    forced = tools.ingest(vault, markdown, lang="ja")
    page = (vault / auto["path"]).read_bytes()
    assert b"\nlang: en\n" in page
    assert (vault / forced["path"]).read_bytes() == page.replace(b"\nlang: en\n", b"\nlang: ja\n", 1)


@pytest.mark.parametrize("markdown,expected_lang", [("English text.", "en"), ("中文内容。", "zh")])
def test_f3_mcp_server_ingest_detects_lang(tmp_path: Path, markdown: str, expected_lang: str):
    pytest.importorskip("mcp.server.fastmcp")
    from octopus_kb_mcp.server import kb_ingest

    vault = _seed_vault(tmp_path)
    result = kb_ingest(str(vault), markdown)
    fm, _ = parse_document((vault / result["path"]).read_text(encoding="utf-8"), strict=True)
    assert fm["lang"] == expected_lang


def test_f3_chinese_docx_with_base64_image_still_detects_zh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    vault = _seed_vault(tmp_path)
    docx = tmp_path / "zh-img.docx"
    docx.write_bytes(b"PK\x03\x04stub")
    # The data URI tips the balance toward English until it is replaced by the asset link.
    body = f"# 中文图解\n\n示意图\n\n![图](data:image/png;base64,{_PNG_1X1_B64})\n"
    assert migrate._detect_lang(body) == "en"
    _install_fake_markitdown(monkeypatch, body)

    res = ingest.ingest_file(docx, vault)
    fm, rewritten = parse_document(res.path.read_text(encoding="utf-8"), strict=True)
    assert "assets/" in rewritten and "data:image" not in rewritten
    assert fm["lang"] == migrate._detect_lang(rewritten) == "zh"
