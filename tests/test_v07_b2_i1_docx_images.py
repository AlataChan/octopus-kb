"""v0.7 batch 2 (I1): DOCX image preservation, link-safe asset writer, limits, and rollback."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import os
import sys
import types
import urllib.parse
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from octopus_kb_compound import ingest
from octopus_kb_compound.cli import main
from octopus_kb_compound.config import ConfigError, load_config
from octopus_kb_compound.frontmatter import parse_document
from octopus_kb_compound.proposals import ValidateInputError
from octopus_kb_compound.txn import MutationOutcome, guarded_replace as real_guarded_replace
from tests.test_apply import _seed


FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
_PNG_B64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
_PNG_BYTES = base64.b64decode(_PNG_B64)
_PNG_SHA12 = hashlib.sha256(_PNG_BYTES).hexdigest()[:12]

_GIF_BYTES = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
_GIF_B64 = base64.b64encode(_GIF_BYTES).decode("ascii")
_GIF_SHA12 = hashlib.sha256(_GIF_BYTES).hexdigest()[:12]

_SVG_BYTES = b'<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"></svg>'
_SVG_B64 = base64.b64encode(_SVG_BYTES).decode("ascii")
_SVG_SHA12 = hashlib.sha256(_SVG_BYTES).hexdigest()[:12]

_EMF_BYTES = b"\x01\x00\x00\x00fake-emf-payload"
_EMF_B64 = base64.b64encode(_EMF_BYTES).decode("ascii")
_EMF_SHA12 = hashlib.sha256(_EMF_BYTES).hexdigest()[:12]

_WMF_BYTES = b"\xd7\xcd\xc6\x9afake-wmf-payload"
_WMF_B64 = base64.b64encode(_WMF_BYTES).decode("ascii")
_WMF_SHA12 = hashlib.sha256(_WMF_BYTES).hexdigest()[:12]


def _write_docx_with_images(
    path: Path,
    *,
    heading: str,
    images: list[tuple[str, str, bytes, str]],
) -> Path:
    """Build a valid minimal DOCX containing ``images``: list of (filename, content_type, data, alt)."""
    body_parts = [
        f'<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>{heading}</w:t></w:r></w:p>',
        "<w:p><w:r><w:t>Intro paragraph.</w:t></w:r></w:p>",
    ]
    rels: list[str] = []
    seen_exts: dict[str, str] = {}
    unique_media: dict[str, bytes] = {}
    for idx, (media_name, ctype, data, alt) in enumerate(images, start=1):
        rid = f"rId{idx}"
        ext = Path(media_name).suffix.lstrip(".").lower()
        seen_exts[ext] = ctype
        unique_media[media_name] = data
        rels.append(
            f'<Relationship Id="{rid}" '
            f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
            f'Target="media/{media_name}"/>'
        )
        alt_escaped = alt.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")
        body_parts.append(
            "<w:p><w:r><w:drawing>"
            '<wp:inline xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing">'
            '<wp:extent cx="9525" cy="9525"/>'
            f'<wp:docPr id="{idx}" name="Picture {idx}" descr="{alt_escaped}"/>'
            '<a:graphic xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
            '<pic:pic xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture">'
            f'<pic:nvPicPr><pic:cNvPr id="{idx}" name="{media_name}" descr="{alt_escaped}"/><pic:cNvPicPr/></pic:nvPicPr>'
            "<pic:blipFill>"
            f'<a:blip xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" r:embed="{rid}"/>'
            "<a:stretch><a:fillRect/></a:stretch>"
            "</pic:blipFill>"
            '<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="9525" cy="9525"/></a:xfrm>'
            '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr>'
            "</pic:pic></a:graphicData></a:graphic></wp:inline>"
            "</w:drawing></w:r></w:p>"
        )
    body_parts.append("<w:p><w:r><w:t>Closing paragraph.</w:t></w:r></w:p>")
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{''.join(body_parts)}</w:body></w:document>"
    )
    ext_defaults = "".join(
        f'<Default Extension="{ext}" ContentType="{ctype}"/>'
        for ext, ctype in sorted(seen_exts.items())
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            f"{ext_defaults}"
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            "</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="word/document.xml"/>'
            "</Relationships>",
        )
        zf.writestr("word/document.xml", doc_xml)
        if rels:
            zf.writestr(
                "word/_rels/document.xml.rels",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                f"{''.join(rels)}"
                "</Relationships>",
            )
            for media_name, data in unique_media.items():
                zf.writestr(f"word/media/{media_name}", data)
    return path


def _install_fake_markitdown(monkeypatch, markdown_text: str) -> list[dict]:
    calls: list[dict] = []
    fake_mod = types.ModuleType("markitdown")

    class FakeStreamInfo:
        def __init__(self, *, extension=None, filename=None, **_kw):
            self.extension = extension
            self.filename = filename

    class FakeMarkItDown:
        def convert_stream(self, stream, *, stream_info=None, **kwargs):
            calls.append(
                {
                    "bytes": stream.read(),
                    "stream_info": stream_info,
                    "kwargs": dict(kwargs),
                }
            )
            return types.SimpleNamespace(text_content=markdown_text)

    fake_mod.MarkItDown = FakeMarkItDown
    fake_mod.StreamInfo = FakeStreamInfo
    monkeypatch.setitem(sys.modules, "markitdown", fake_mod)
    return calls


@pytest.mark.parametrize(
    ("fixture_name", "expected_alt"),
    [
        ("two.docx", ""),
        ("alt.docx", "Fig [1] chart"),
    ],
)
def test_i1_two_and_alt_docx_preserve_deduplicated_images_end_to_end(
    tmp_path: Path, capsys, fixture_name: str, expected_alt: str
):
    pytest.importorskip("markitdown")
    vault = _seed(tmp_path / fixture_name.replace(".", "_"))
    fixture = FIXTURES_DIR / fixture_name
    expected_source_sha = hashlib.sha256(fixture.read_bytes()).hexdigest()

    rc = main(["ingest-file", str(fixture), "--vault", str(vault)])
    captured = capsys.readouterr()
    assert rc == 0, captured.err
    assert captured.err.strip() == ""
    assert f"source_sha256: {expected_source_sha}" in captured.out
    assert "asset_count: 1" in captured.out
    assert "images_dropped: 0" in captured.out

    page_path = Path(captured.out.splitlines()[0].strip())
    assert page_path == vault / "raw" / "sample.md"
    text = page_path.read_text(encoding="utf-8")
    fm = yaml.safe_load(text.split("---\n", 2)[1])
    _, body = parse_document(text)

    assert fm["asset_count"] == 1
    assert fm["images_dropped"] == 0
    assert "images_unsupported" not in fm
    assert fm["source_file"] == fixture_name
    assert fm["source_sha256"] == expected_source_sha

    asset_dir = vault / "raw" / "assets" / "sample"
    asset_files = sorted(p.name for p in asset_dir.iterdir())
    assert asset_files == [f"{_PNG_SHA12}.png"]
    assert (asset_dir / f"{_PNG_SHA12}.png").read_bytes() == _PNG_BYTES

    expected_link = f"![{expected_alt}](assets/sample/{_PNG_SHA12}.png)"
    assert body.count(expected_link) == 2
    assert "data:image/" not in body
    assert (page_path.parent / f"assets/sample/{_PNG_SHA12}.png").resolve() == (
        asset_dir / f"{_PNG_SHA12}.png"
    ).resolve()

    # Frontmatter validates cleanly with validate-frontmatter
    vf_rc = main(["validate-frontmatter", str(page_path)])
    assert vf_rc == 0


def test_i1_malformed_base64_oversize_emf_wmf_svg_and_unknown_mime(
    tmp_path: Path, monkeypatch, capsys
):
    vault = _seed(tmp_path / "vault")
    (vault / ".octopus-kb").mkdir(exist_ok=True)
    # 100 bytes per-image, 200 bytes total
    (vault / ".octopus-kb" / "config.toml").write_text(
        "version = 1\n\n[ingest]\nmax_image_bytes = 100\nmax_total_image_bytes = 200\n",
        encoding="utf-8",
    )
    cfg = load_config(vault)
    assert cfg.ingest.max_image_bytes == 100
    assert cfg.ingest.max_total_image_bytes == 200

    oversize_bytes = b"\x89PNG\r\n\x1a\n" + b"X" * 120
    oversize_b64 = base64.b64encode(oversize_bytes).decode("ascii")
    jpeg_bytes = b"\xff\xd8\xff\xe0fake-jpeg"
    jpeg_b64 = base64.b64encode(jpeg_bytes).decode("ascii")
    jpeg_sha12 = hashlib.sha256(jpeg_bytes).hexdigest()[:12]
    unknown_bytes = b"mystery-binary-payload"
    unknown_b64 = base64.b64encode(unknown_bytes).decode("ascii")
    unknown_sha12 = hashlib.sha256(unknown_bytes).hexdigest()[:12]
    # Another image that fits per-image (90 <= 100) but pushes total over 200
    extra_bytes = b"Z" * 90
    extra_b64 = base64.b64encode(extra_bytes).decode("ascii")

    md = (
        "# Mixed Media Doc\n\n"
        f"![Bad B64](data:image/png;base64,!!!not-valid-base64!!!)\n\n"
        f"![Truncated](data:image/png;base64...)\n\n"
        f"![Too Big](data:image/png;base64,{oversize_b64})\n\n"
        f"![Vector](data:image/svg+xml;base64,{_SVG_B64})\n\n"
        f"![Photo](data:image/jpeg;base64,{jpeg_b64})\n\n"
        f"![Legacy EMF](data:image/x-emf;base64,{_EMF_B64})\n\n"
        f"![Legacy WMF](data:image/x-wmf;base64,{_WMF_B64})\n\n"
        f"![Mystery](data:image/heic;base64,{unknown_b64})\n\n"
        f"![Total Over](data:image/webp;base64,{extra_b64})\n\n"
        f"![Photo Again](data:image/jpeg;base64,{jpeg_b64})\n"
    )
    calls = _install_fake_markitdown(monkeypatch, md)
    src_docx = tmp_path / "mixed.docx"
    src_docx.write_bytes(b"synthetic-docx")

    rc = main(["ingest-file", str(src_docx), "--vault", str(vault)])
    captured = capsys.readouterr()
    assert rc == 0, captured.err
    assert calls and calls[0]["kwargs"].get("keep_data_uris") is True

    page_path = Path(captured.out.splitlines()[0].strip())
    text = page_path.read_text(encoding="utf-8")
    fm = yaml.safe_load(text.split("---\n", 2)[1])
    _, body = parse_document(text)

    # 5 distinct preserved assets: svg, jpg, emf, wmf, bin; 4 dropped: bad b64, truncated, oversize, total-over
    assert fm["asset_count"] == 5
    assert fm["images_dropped"] == 4
    assert fm["images_unsupported"] == 2
    assert "asset_count: 5" in captured.out
    assert "images_dropped: 4" in captured.out
    assert "images_unsupported: 2" in captured.out

    # Warnings go to stderr, never into the page body
    assert captured.err.strip() != ""
    assert "warning:" in captured.err.lower()
    assert "warning:" not in body.lower()

    # Check placeholders
    assert "![Bad B64](#image-unavailable)" in body
    assert "![Truncated](#image-unavailable)" in body
    assert "![Too Big](#image-unavailable)" in body
    assert "![Total Over](#image-unavailable)" in body

    # Check preserved links and SVG saved as file (never inlined)
    asset_dir = vault / "raw" / "assets" / "mixed-media-doc"
    assert (asset_dir / f"{_SVG_SHA12}.svg").read_bytes() == _SVG_BYTES
    assert "<svg" not in body
    assert f"![Vector](assets/mixed-media-doc/{_SVG_SHA12}.svg)" in body
    assert (asset_dir / f"{jpeg_sha12}.jpg").read_bytes() == jpeg_bytes
    assert body.count(f"assets/mixed-media-doc/{jpeg_sha12}.jpg") == 2
    assert (asset_dir / f"{_EMF_SHA12}.emf").read_bytes() == _EMF_BYTES
    assert (asset_dir / f"{_WMF_SHA12}.wmf").read_bytes() == _WMF_BYTES
    assert (asset_dir / f"{unknown_sha12}.bin").read_bytes() == unknown_bytes


def test_i1_config_image_limits_defaults_and_validation(tmp_path: Path):
    vault = _seed(tmp_path / "vault")
    cfg = load_config(vault)
    assert cfg.ingest.max_image_bytes == 20 * 1024 * 1024
    assert cfg.ingest.max_total_image_bytes == 200 * 1024 * 1024

    (vault / ".octopus-kb").mkdir(exist_ok=True)
    for key in ("max_image_bytes", "max_total_image_bytes"):
        for bad in ("0", "-5", '"100"', "true"):
            (vault / ".octopus-kb" / "config.toml").write_text(
                f"version = 1\n\n[ingest]\n{key} = {bad}\n",
                encoding="utf-8",
            )
            with pytest.raises(ConfigError):
                load_config(vault)


def test_i1_symlinked_assets_dir_and_hardlinked_leaf_refuse(tmp_path: Path, capsys):
    pytest.importorskip("markitdown")
    vault = _seed(tmp_path / "vault_sym")
    outside = tmp_path / "outside"
    outside.mkdir()
    (vault / "raw" / "assets").symlink_to(outside)

    rc = main(["ingest-file", str(FIXTURES_DIR / "two.docx"), "--vault", str(vault)])
    err = capsys.readouterr().err
    assert rc == 2
    assert "control_tree_unsafe" in err
    assert list(outside.iterdir()) == []
    assert not (vault / "raw" / "sample.md").exists()

    # Hard-linked asset leaf refuses
    vault2 = _seed(tmp_path / "vault_hl")
    asset_dir = vault2 / "raw" / "assets" / "sample"
    asset_dir.mkdir(parents=True)
    decoy = tmp_path / "decoy.png"
    decoy.write_bytes(_PNG_BYTES)
    os.link(decoy, asset_dir / f"{_PNG_SHA12}.png")

    rc2 = main(["ingest-file", str(FIXTURES_DIR / "two.docx"), "--vault", str(vault2)])
    err2 = capsys.readouterr().err
    assert rc2 == 2
    assert "control_tree_unsafe" in err2
    assert not (vault2 / "raw" / "sample.md").exists()


def test_i1_existing_asset_same_bytes_reused_different_bytes_refused(tmp_path: Path, capsys):
    pytest.importorskip("markitdown")
    # Identical pre-existing bytes -> reused cleanly
    vault = _seed(tmp_path / "vault_reuse")
    asset_dir = vault / "raw" / "assets" / "sample"
    asset_dir.mkdir(parents=True)
    existing = asset_dir / f"{_PNG_SHA12}.png"
    existing.write_bytes(_PNG_BYTES)

    rc = main(["ingest-file", str(FIXTURES_DIR / "two.docx"), "--vault", str(vault)])
    out = capsys.readouterr().out
    assert rc == 0
    assert "asset_count: 1" in out
    assert existing.read_bytes() == _PNG_BYTES
    assert (vault / "raw" / "sample.md").is_file()

    # Different bytes at same hash filename -> refused
    vault2 = _seed(tmp_path / "vault_conflict")
    asset_dir2 = vault2 / "raw" / "assets" / "sample"
    asset_dir2.mkdir(parents=True)
    corrupted = asset_dir2 / f"{_PNG_SHA12}.png"
    corrupted.write_bytes(b"different-bytes-at-same-name")

    rc2 = main(["ingest-file", str(FIXTURES_DIR / "two.docx"), "--vault", str(vault2)])
    err2 = capsys.readouterr().err
    assert rc2 == 2
    assert "ingest_asset_conflict" in err2
    assert corrupted.read_bytes() == b"different-bytes-at-same-name"
    assert not (vault2 / "raw" / "sample.md").exists()


def test_i1_page_write_failure_cleans_up_only_new_assets_not_reused(tmp_path: Path, monkeypatch):
    vault = _seed(tmp_path / "vault")
    asset_dir = vault / "raw" / "assets" / "two-img"
    asset_dir.mkdir(parents=True)
    reused = asset_dir / f"{_PNG_SHA12}.png"
    reused.write_bytes(_PNG_BYTES)
    new_asset = asset_dir / f"{_GIF_SHA12}.gif"

    md = (
        "# Two Img\n\n"
        f"![Reused](data:image/png;base64,{_PNG_B64})\n\n"
        f"![Brand New](data:image/gif;base64,{_GIF_B64})\n"
    )
    _install_fake_markitdown(monkeypatch, md)
    src = tmp_path / "two-img.docx"
    src.write_bytes(b"docx")

    seen_new_asset_before_page_fail = False

    def fail_on_page(path: Path, expected, data: bytes, **kwargs):
        nonlocal seen_new_asset_before_page_fail
        if path.suffix == ".md":
            # Assets must already be on disk BEFORE page write is attempted
            seen_new_asset_before_page_fail = new_asset.is_file()
            return MutationOutcome(ok=False, reason="target_already_exists")
        return real_guarded_replace(path, expected, data, **kwargs)

    with patch.object(ingest, "guarded_replace", side_effect=fail_on_page):
        with pytest.raises(ValidateInputError, match=r"ingest_destination_conflict"):
            ingest.ingest_file(src, vault)

    assert seen_new_asset_before_page_fail is True
    assert not new_asset.exists(), "newly created asset must be rolled back on page write failure"
    assert reused.is_file() and reused.read_bytes() == _PNG_BYTES, "pre-existing reused asset must survive"
    assert not (vault / "raw" / "two-img.md").exists()


def test_i1_collision_suffixed_page_and_assets_folder_match(tmp_path: Path, capsys):
    pytest.importorskip("markitdown")
    vault = _seed(tmp_path / "vault")
    fixture = FIXTURES_DIR / "two.docx"

    assert main(["ingest-file", str(fixture), "--vault", str(vault)]) == 0
    first_path = Path(capsys.readouterr().out.splitlines()[0].strip())
    assert main(["ingest-file", str(fixture), "--vault", str(vault)]) == 0
    second_path = Path(capsys.readouterr().out.splitlines()[0].strip())

    assert first_path == vault / "raw" / "sample.md"
    assert second_path == vault / "raw" / "sample-2.md"
    assert (vault / "raw" / "assets" / "sample" / f"{_PNG_SHA12}.png").is_file()
    assert (vault / "raw" / "assets" / "sample-2" / f"{_PNG_SHA12}.png").is_file()
    assert f"assets/sample-2/{_PNG_SHA12}.png" in second_path.read_text(encoding="utf-8")


def test_i1_cjk_and_long_titles_and_nested_escaped_relpath(tmp_path: Path, capsys):
    pytest.importorskip("markitdown")
    vault = _seed(tmp_path / "vault")
    long_cjk_title = "企业级知识库多模态文档预处理与架构设计规范说明" * 3
    docx_path = _write_docx_with_images(
        tmp_path / "cjk-long.docx",
        heading=long_cjk_title,
        images=[("image1.png", "image/png", _PNG_BYTES, "架构图")],
    )

    rc = main(["ingest-file", str(docx_path), "--vault", str(vault)])
    captured = capsys.readouterr()
    assert rc == 0, captured.err
    page_path = Path(captured.out.splitlines()[0].strip())
    assert len(page_path.name.encode("utf-8")) <= 120
    stem = page_path.stem
    assert len(stem.encode("utf-8")) <= 120
    asset_file = vault / "raw" / "assets" / stem / f"{_PNG_SHA12}.png"
    assert asset_file.is_file()
    assert asset_file.read_bytes() == _PNG_BYTES
    assert f"![架构图](assets/{stem}/{_PNG_SHA12}.png)" in page_path.read_text(encoding="utf-8")

    # Nested raw subdirectory with spaces, parentheses, and angle brackets in dir name
    tricky_dir = vault / "raw" / "sub dir (1) <v>"
    tricky_page = ingest.generate_raw_page(
        f"# Nested\n\n![Pic](data:image/png;base64,{_PNG_B64})\n",
        {"title": "Nested", "original_format": "docx", "ingest_method": "markitdown"},
        tricky_dir,
        vault=vault,
    )
    body = parse_document(tricky_page.read_text(encoding="utf-8"))[1]
    assert f"![Pic](../assets/nested/{_PNG_SHA12}.png)" in body
    assert (tricky_page.parent / f"../assets/nested/{_PNG_SHA12}.png").resolve() == (
        vault / "raw" / "assets" / "nested" / f"{_PNG_SHA12}.png"
    ).resolve()

    # Link-target escaper handles spaces, ), and <> cleanly and round-trips through unquote
    escaped = ingest._escape_markdown_link_target("assets/my dir (1) <v>/431ced6916a2.png")
    assert " " not in escaped and ")" not in escaped and "<" not in escaped and ">" not in escaped
    assert urllib.parse.unquote(escaped) == "assets/my dir (1) <v>/431ced6916a2.png"


def test_i1_mcp_kb_ingest_unchanged_and_s0_golden_pinned(tmp_path: Path):
    mcp_src = Path(__file__).resolve().parents[1] / "mcp"
    if str(mcp_src) not in sys.path:
        sys.path.insert(0, str(mcp_src))
    from octopus_kb_mcp.tools import ingest as mcp_ingest

    vault = _seed(tmp_path / "vault")
    res = mcp_ingest(vault, "# Golden Source\n\nFixed body.\n", title="Golden Source", tags=["golden"], lang="zh")
    written = (vault / res["path"]).read_bytes()
    pinned = (FIXTURES_DIR / "phase1c" / "s0" / "ingest-bytes.bin").read_bytes()
    assert written == pinned

    # kb_ingest does NOT process data URIs (kept unchanged per Architect decision)
    md_with_uri = f"# Direct MD\n\n![Inline](data:image/png;base64,{_PNG_B64})\n"
    res2 = mcp_ingest(vault, md_with_uri, title="Direct MD")
    assert f"data:image/png;base64,{_PNG_B64}" in (vault / res2["path"]).read_text(encoding="utf-8")
    assert not (vault / "raw" / "assets").exists()


def test_i1_other_formats_pdf_and_html_unchanged(tmp_path: Path, capsys, monkeypatch):
    pytest.importorskip("markitdown")
    vault = _seed(tmp_path / "vault")
    has_real_pdf = (
        importlib.util.find_spec("markitdown") is not None
        and importlib.util.find_spec("pdfplumber") is not None
    )
    if not has_real_pdf:
        _install_fake_markitdown(monkeypatch, "# One PDF\n\nText only.\n")
    pdf_rc = main(["ingest-file", str(FIXTURES_DIR / "one.pdf"), "--vault", str(vault)])
    pdf_cap = capsys.readouterr()
    assert pdf_rc == 0, pdf_cap.err
    assert "images_dropped: unknown" in pdf_cap.out
    assert "asset_count:" not in pdf_cap.out
    assert "unknown" in pdf_cap.err
    pdf_page = Path(pdf_cap.out.splitlines()[0].strip())
    pdf_fm = yaml.safe_load(pdf_page.read_text(encoding="utf-8").split("---\n", 2)[1])
    assert pdf_fm["images_dropped"] == "unknown"
    assert "asset_count" not in pdf_fm

    if not has_real_pdf:
        monkeypatch.undo()
    html_file = tmp_path / "sample.html"
    html_file.write_text(
        f'<html><body><h1>HTML Page</h1><img src="data:image/png;base64,{_PNG_B64}"/></body></html>',
        encoding="utf-8",
    )
    html_rc = main(["ingest-file", str(html_file), "--vault", str(vault)])
    html_cap = capsys.readouterr()
    assert html_rc == 0, html_cap.err
    assert "images_dropped: unknown" in html_cap.out
    assert "asset_count:" not in html_cap.out
    assert not (vault / "raw" / "assets").exists()


def test_i1_programmatic_docx_with_jpeg_and_emf_end_to_end(tmp_path: Path, capsys):
    pytest.importorskip("markitdown")
    vault = _seed(tmp_path / "vault")
    jpeg_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
    jpeg_sha12 = hashlib.sha256(jpeg_bytes).hexdigest()[:12]
    docx_path = _write_docx_with_images(
        tmp_path / "real-media.docx",
        heading="Real Media",
        images=[
            ("photo.jpg", "image/jpeg", jpeg_bytes, "Photo"),
            ("vector.emf", "image/x-emf", _EMF_BYTES, "Vector EMF"),
        ],
    )
    rc = main(["ingest-file", str(docx_path), "--vault", str(vault)])
    cap = capsys.readouterr()
    assert rc == 0, cap.err
    assert "asset_count: 2" in cap.out
    assert "images_unsupported: 1" in cap.out
    assert "images_dropped: 0" in cap.out
    assert "unsupported" in cap.err.lower()

    page = Path(cap.out.splitlines()[0].strip())
    text = page.read_text(encoding="utf-8")
    fm = yaml.safe_load(text.split("---\n", 2)[1])
    assert fm["asset_count"] == 2
    assert fm["images_unsupported"] == 1
    assert fm["images_dropped"] == 0
    assert (vault / "raw" / "assets" / "real-media" / f"{jpeg_sha12}.jpg").read_bytes() == jpeg_bytes
    assert (vault / "raw" / "assets" / "real-media" / f"{_EMF_SHA12}.emf").read_bytes() == _EMF_BYTES
    assert f"![Photo](assets/real-media/{jpeg_sha12}.jpg)" in text
    assert f"![Vector EMF](assets/real-media/{_EMF_SHA12}.emf)" in text


@pytest.mark.parametrize(
    ("mime", "payload", "ext"),
    [("image/png", _PNG_BYTES, "png"), ("image/svg+xml", _SVG_BYTES, "svg")],
)
@pytest.mark.parametrize("alt", ["[diagram", "caption]", "end\\"])
def test_e3_real_docx_unbalanced_alt_over_limit_and_preserved(
    tmp_path: Path, mime: str, payload: bytes, ext: str, alt: str
):
    pytest.importorskip("markitdown")
    docx_path = _write_docx_with_images(
        tmp_path / "sample.docx",
        heading="Image",
        images=[(f"figure.{ext}", mime, payload, alt)],
    )

    # Over-limit cap: data URI MUST be removed, counted as dropped, with warning
    v_cap = _seed(tmp_path / "v_cap")
    res_cap = ingest.ingest_file(docx_path, v_cap, max_image_bytes=2)
    cap_text = res_cap.path.read_text(encoding="utf-8")
    assert f"data:{mime};base64," not in cap_text
    assert "#image-unavailable" in cap_text
    assert res_cap.images_dropped == 1
    assert res_cap.asset_count == 0
    assert res_cap.warnings

    # Default limits: asset preserved and URI replaced cleanly
    v_ok = _seed(tmp_path / "v_ok")
    res_ok = ingest.ingest_file(docx_path, v_ok)
    ok_text = res_ok.path.read_text(encoding="utf-8")
    sha12 = hashlib.sha256(payload).hexdigest()[:12]
    assert f"data:{mime};base64," not in ok_text
    assert f"assets/image/{sha12}.{ext}" in ok_text
    assert res_ok.asset_count == 1
    assert res_ok.images_dropped == 0
    assert (v_ok / "raw" / "assets" / "image" / f"{sha12}.{ext}").read_bytes() == payload


def test_e3_pre_decode_bounds_skip_b64decode_for_per_image_and_remaining_budget(tmp_path: Path):
    vault = _seed(tmp_path / "vault")
    big_payload = base64.b64encode(b"x" * 1_048_576).decode("ascii")
    with patch.object(ingest.base64, "b64decode", wraps=base64.b64decode) as decode_spy:
        res = ingest._write_raw_page_with_result(
            f"![figure](data:image/png;base64,{big_payload})",
            {"original_format": "docx", "title": "Limit"},
            vault / "raw",
            vault=vault,
            max_image_bytes=2,
        )
        assert decode_spy.call_count == 0
    assert res.images_dropped == 1
    assert res.asset_count == 0
    assert "data:image/png;base64," not in res.path.read_text(encoding="utf-8")

    # Second distinct image exceeding remaining document budget is also skipped BEFORE decode
    img1 = b"A" * 50
    img2 = b"B" * 40
    b64_1 = base64.b64encode(img1).decode("ascii")
    b64_2 = base64.b64encode(img2).decode("ascii")
    body = f"![one](data:image/png;base64,{b64_1})\n\n![two](data:image/png;base64,{b64_2})\n"
    with patch.object(ingest.base64, "b64decode", wraps=base64.b64decode) as decode_spy2:
        res2 = ingest._write_raw_page_with_result(
            body,
            {"original_format": "docx", "title": "Budget"},
            vault / "raw",
            vault=vault,
            max_image_bytes=100,
            max_total_image_bytes=60,
        )
        assert decode_spy2.call_count == 1
    assert res2.asset_count == 1
    assert res2.images_dropped == 1
    assert "![two](#image-unavailable)" in res2.path.read_text(encoding="utf-8")


def test_e3_same_bytes_other_mime_deduped_and_billed_once_with_canonical_ext(tmp_path: Path):
    vault = _seed(tmp_path / "vault")
    png_b64 = base64.b64encode(_PNG_BYTES).decode("ascii")
    body = f"![](data:image/png;base64,{png_b64}) ![](data:image/x-png;base64,{png_b64})"

    r1 = ingest._write_raw_page_with_result(
        body, {"original_format": "docx", "title": "Dup"}, vault / "raw", vault=vault
    )
    assert r1.asset_count == 1
    assert r1.images_dropped == 0
    assert sorted(p.name for p in (vault / "raw" / "assets" / "dup").iterdir()) == [
        f"{_PNG_SHA12}.png"
    ]

    # Budget equal to exactly one image retains BOTH placements
    r2 = ingest._write_raw_page_with_result(
        body,
        {"original_format": "docx", "title": "Dup"},
        vault / "raw",
        vault=vault,
        max_total_image_bytes=len(_PNG_BYTES),
    )
    assert r2.asset_count == 1
    assert r2.images_dropped == 0
    _, r2_body = parse_document(r2.path.read_text(encoding="utf-8"))
    assert r2_body.count(f"assets/dup-2/{_PNG_SHA12}.png") == 2

    # First occurrence image/pjpeg -> canonical .jpg, second image/jpeg reuses it
    jpg_bytes = b"\xff\xd8\xff\xe0canonical-jpg"
    jpg_b64 = base64.b64encode(jpg_bytes).decode("ascii")
    jpg_sha12 = hashlib.sha256(jpg_bytes).hexdigest()[:12]
    r3 = ingest._write_raw_page_with_result(
        f"![](data:image/pjpeg;base64,{jpg_b64}) ![](data:image/jpeg;base64,{jpg_b64})",
        {"original_format": "docx", "title": "JpegAlias"},
        vault / "raw",
        vault=vault,
        max_total_image_bytes=len(jpg_bytes),
    )
    assert r3.asset_count == 1
    assert r3.images_dropped == 0
    assert (vault / "raw" / "assets" / "jpegalias" / f"{jpg_sha12}.jpg").read_bytes() == jpg_bytes


def test_e3_bare_and_html_data_uris_replaced_uri_only_and_code_examples_preserved(tmp_path: Path):
    vault = _seed(tmp_path / "vault")
    body = (
        "# Code And Raw URIs\n\n"
        f'<img src="data:image/png;base64,{_PNG_B64}">\n\n'
        f"Bare bad: data:image/png;base64,!!!invalid!!!\n\n"
        f"Inline code kept: `![code](data:image/png;base64,{_PNG_B64})`\n\n"
        "```markdown\n"
        f"![fenced](data:image/png;base64,{_PNG_B64})\n"
        "```\n"
    )
    res = ingest._write_raw_page_with_result(
        body, {"original_format": "docx", "title": "Code And Raw URIs"}, vault / "raw", vault=vault
    )
    text = res.path.read_text(encoding="utf-8")
    assert res.asset_count == 1
    assert res.images_dropped == 1
    assert f'<img src="assets/code-and-raw-uris/{_PNG_SHA12}.png">' in text
    assert "Bare bad: #image-unavailable" in text
    # Code examples stay verbatim
    assert f"`![code](data:image/png;base64,{_PNG_B64})`" in text
    assert f"![fenced](data:image/png;base64,{_PNG_B64})" in text


def test_s11_parse_markdown_images_4000_unmatched_openers_under_0_05s():
    from time import perf_counter
    from octopus_kb_compound.links import parse_markdown_images

    for pattern in ("![" * 4000, "![a](" * 4000, "![a](" * 4000 + ")"):
        t0 = perf_counter()
        res = parse_markdown_images(pattern)
        elapsed = perf_counter() - t0
        assert elapsed < 0.05, f"parse_markdown_images took {elapsed:.4f}s (expected < 0.05s)"
        if pattern.endswith(")"):
            assert len(res) == 1
        else:
            assert res == []


def test_f4_bare_image_uri_preserves_adjacent_prose_punctuation_and_quoted_params(tmp_path: Path):
    vault = _seed(tmp_path / "vault")
    uri = "data:image/png;base64,YWJj"  # decodes to b"abc"
    abc_sha12 = hashlib.sha256(b"abc").hexdigest()[:12]

    # 1. CJK comma + prose stays byte-identical
    r1 = ingest._write_raw_page_with_result(
        f"# Prose\n\n图 {uri}，后面的说明应该保留\n",
        {"original_format": "docx", "title": "Prose"},
        vault / "raw",
        vault=vault,
    )
    assert r1.asset_count == 1
    assert r1.images_dropped == 0
    _, b1 = parse_document(r1.path.read_text(encoding="utf-8"))
    assert f"图 assets/prose/{abc_sha12}.png，后面的说明应该保留" in b1

    # 2. Trailing English period stays byte-identical
    r2 = ingest._write_raw_page_with_result(
        f"# Period\n\nDiagram {uri}.\n",
        {"original_format": "docx", "title": "Period"},
        vault / "raw",
        vault=vault,
    )
    assert r2.asset_count == 1
    assert r2.images_dropped == 0
    _, b2 = parse_document(r2.path.read_text(encoding="utf-8"))
    assert f"Diagram assets/period/{abc_sha12}.png." in b2

    # 3. Malformed bare base64 payload replaces ONLY the URI span and keeps adjacent prose
    r3 = ingest._write_raw_page_with_result(
        "# BadBare\n\n图 data:image/png;base64,YWJjX，后面说明保留。\n",
        {"original_format": "docx", "title": "BadBare"},
        vault / "raw",
        vault=vault,
    )
    assert r3.asset_count == 0
    assert r3.images_dropped == 1
    _, b3 = parse_document(r3.path.read_text(encoding="utf-8"))
    assert "图 #image-unavailable，后面说明保留。" in b3

    # 4. Quoted MIME parameter is matched and extracted
    r4 = ingest._write_raw_page_with_result(
        '# QuotedParam\n\ndata:image/png;charset="utf-8";base64,YWJj\n',
        {"original_format": "docx", "title": "QuotedParam"},
        vault / "raw",
        vault=vault,
    )
    assert r4.asset_count == 1
    assert r4.images_dropped == 0
    _, b4 = parse_document(r4.path.read_text(encoding="utf-8"))
    assert f"assets/quotedparam/{abc_sha12}.png" in b4
    assert "data:image/" not in b4


def test_f4_non_image_data_uris_left_untouched_and_unbilled(tmp_path: Path):
    vault = _seed(tmp_path / "vault")
    body = (
        "# NonImage\n\n"
        "Bare text URI: data:text/plain;base64,YWJj\n\n"
        "Link text URI: ![](data:text/plain;base64,YWJj)\n\n"
        "Real image: ![](data:image/png;base64,eHl6)\n"
    )
    # Budget is exactly 3 bytes (b"xyz"); non-image URIs must NOT consume budget or become .bin
    res = ingest._write_raw_page_with_result(
        body,
        {"original_format": "docx", "title": "NonImage"},
        vault / "raw",
        vault=vault,
        max_total_image_bytes=3,
    )
    text = res.path.read_text(encoding="utf-8")
    assert res.asset_count == 1
    assert res.images_dropped == 0
    assert "Bare text URI: data:text/plain;base64,YWJj" in text
    assert "Link text URI: ![](data:text/plain;base64,YWJj)" in text
    assert not list((vault / "raw").rglob("*.bin"))
    assert len(list((vault / "raw").rglob("*.png"))) == 1


def test_f4_escaped_backticks_do_not_mask_images_while_real_code_spans_still_mask(tmp_path: Path):
    vault = _seed(tmp_path / "vault")
    uri = "data:image/png;base64,YWJj"
    abc_sha12 = hashlib.sha256(b"abc").hexdigest()[:12]
    mark = "\\`"

    # 1. Backslash-escaped backticks around an over-limit image MUST NOT exempt it
    r1 = ingest._write_raw_page_with_result(
        f"# EscapedOverLimit\n\n{mark}![]({uri}){mark}\n",
        {"original_format": "docx", "title": "EscapedOverLimit"},
        vault / "raw",
        vault=vault,
        max_image_bytes=1,
    )
    t1 = r1.path.read_text(encoding="utf-8")
    assert uri not in t1
    assert r1.images_dropped == 1
    assert r1.asset_count == 0
    assert f"{mark}![](#image-unavailable){mark}" in t1

    # 2. Backslash-escaped backticks around a bare URI extract it; double-backslash real code stays masked
    r2 = ingest._write_raw_page_with_result(
        f"# EscapedAndReal\n\n{mark}{uri}{mark}\n\n"
        f"Real: \\\\`{uri}`\n\n"
        f"Literal backslash code: `\\` then ![]({uri}) and `x`\n",
        {"original_format": "docx", "title": "EscapedAndReal"},
        vault / "raw",
        vault=vault,
    )
    t2 = r2.path.read_text(encoding="utf-8")
    assert r2.asset_count == 1
    assert r2.images_dropped == 0
    assert f"{mark}assets/escapedandreal/{abc_sha12}.png{mark}" in t2
    assert f"Real: \\\\`{uri}`" in t2
    assert f"Literal backslash code: `\\` then ![](assets/escapedandreal/{abc_sha12}.png) and `x`" in t2


def test_f5_linear_scans_quoted_line_and_malformed_slash_mime_under_0_05s():
    from time import perf_counter
    from octopus_kb_compound.links import parse_markdown_images

    for quoted_input in (
        "That's " + "![](" * 2000 + ")",
        'He said "hi" ' + "![](" * 2000 + ")",
    ):
        t0 = perf_counter()
        res = parse_markdown_images(quoted_input)
        elapsed = perf_counter() - t0
        assert elapsed < 0.05, f"parse_markdown_images(quoted) took {elapsed:.4f}s (expected < 0.05s)"
        assert len(res) == 1

    malformed_mime = "data:image/" + "abc/" * 2000 + "xyz"
    t1 = perf_counter()
    matches = list(ingest._DATA_BASE64_URI_RE.finditer(malformed_mime))
    elapsed_mime = perf_counter() - t1
    assert elapsed_mime < 0.05, f"_DATA_BASE64_URI_RE(malformed_mime) took {elapsed_mime:.4f}s"
    assert matches == []
