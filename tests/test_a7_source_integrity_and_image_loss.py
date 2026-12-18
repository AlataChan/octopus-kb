"""A7 regression tests: unledgered source integrity (M3, F9) and image-loss reporting (C2, F8)."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import sys
import types
import zipfile
from pathlib import Path

import yaml

from octopus_kb_compound import audit
from octopus_kb_compound.apply import apply_proposal, validate_proposal_file
from octopus_kb_compound.cli import main
from octopus_kb_compound.inbox import accept_inbox
from tests.test_apply import _append_log_proposal, _seed


_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _seed_with_raw(tmp_path: Path, name: str = "vault") -> Path:
    vault = _seed(tmp_path / name)
    (vault / "raw").mkdir(exist_ok=True)
    (vault / "raw" / "x.md").write_text("actual source\n", encoding="utf-8")
    return vault


def _write_prop(vault: Path, proposal_id: str = "p-m3", confidence: float = 1.0) -> Path:
    proposal = _append_log_proposal(proposal_id)
    proposal["source"]["sha256"] = hashlib.sha256((vault / "raw" / "x.md").read_bytes()).hexdigest()
    proposal["operations"][0]["confidence"] = confidence
    dest = vault / ".octopus-kb" / "proposals" / f"{proposal_id}.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(proposal), encoding="utf-8")
    return dest


def _parse_frontmatter_yaml(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\n")
    fm_text = text.split("---\n", 2)[1]
    return yaml.safe_load(fm_text)


def _write_minimal_docx(path: Path, *, image_placements: int = 0) -> Path:
    """Create a valid minimal OOXML DOCX with 0 or N placements of one PNG using stdlib only."""
    drawing = (
        "<w:p><w:r><w:drawing>"
        '<wp:inline xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing">'
        '<wp:extent cx="9525" cy="9525"/>'
        '<wp:docPr id="1" name="Picture 1"/>'
        '<a:graphic xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
        '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
        '<pic:pic xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture">'
        "<pic:nvPicPr><pic:cNvPr id=\"0\" name=\"image1.png\"/><pic:cNvPicPr/></pic:nvPicPr>"
        "<pic:blipFill>"
        '<a:blip xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" r:embed="rId1"/>'
        "<a:stretch><a:fillRect/></a:stretch>"
        "</pic:blipFill>"
        "<pic:spPr><a:xfrm><a:off x=\"0\" y=\"0\"/><a:ext cx=\"9525\" cy=\"9525\"/></a:xfrm>"
        "<a:prstGeom prst=\"rect\"><a:avLst/></a:prstGeom></pic:spPr>"
        "</pic:pic></a:graphicData></a:graphic></wp:inline>"
        "</w:drawing></w:r></w:p>"
    )
    body_parts = ['<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Sample</w:t></w:r></w:p>']
    body_parts.append("<w:p><w:r><w:t>Before</w:t></w:r></w:p>")
    for idx in range(image_placements):
        body_parts.append(drawing)
        if idx + 1 < image_placements:
            body_parts.append("<w:p><w:r><w:t>Middle</w:t></w:r></w:p>")
    body_parts.append("<w:p><w:r><w:t>After</w:t></w:r></w:p>")
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{''.join(body_parts)}</w:body></w:document>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Default Extension="png" ContentType="image/png"/>'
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
        if image_placements > 0:
            zf.writestr(
                "word/_rels/document.xml.rels",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
                'Target="media/image1.png"/>'
                "</Relationships>",
            )
            zf.writestr("word/media/image1.png", _TINY_PNG)
    return path


def _write_minimal_one_image_pdf(path: Path) -> Path:
    """Create a valid single-page PDF containing one 1x1 RGB image XObject using stdlib only."""
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 100 100] "
            b"/Resources << /XObject << /Im0 4 0 R >> >> /Contents 5 0 R >>\nendobj\n"
        ),
        (
            b"4 0 obj\n<< /Type /XObject /Subtype /Image /Width 1 /Height 1 "
            b"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Length 3 >>\nstream\n"
            b"\xff\x00\x00\nendstream\nendobj\n"
        ),
        (
            b"5 0 obj\n<< /Length 31 >>\nstream\n"
            b"q 50 0 0 50 10 10 cm /Im0 Do Q\nendstream\nendobj\n"
        ),
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    path.write_bytes(bytes(out))
    return path


def _install_fake_markitdown(monkeypatch, text_by_name: dict[str, str]) -> None:
    fake_module = types.ModuleType("markitdown")

    class FakeStreamInfo:
        def __init__(self, *, extension=None, filename=None, **_kw):
            self.extension = extension
            self.filename = filename

    class FakeMarkItDown:
        def convert_stream(self, stream, *, stream_info=None, **kwargs):
            name = stream_info.filename if stream_info is not None else ""
            return types.SimpleNamespace(text_content=text_by_name[name])

    fake_module.MarkItDown = FakeMarkItDown
    fake_module.StreamInfo = FakeStreamInfo
    monkeypatch.setitem(sys.modules, "markitdown", fake_module)


def test_v_probe_m3_changed_unledgered_source_rejected_at_apply(tmp_path):
    vault = _seed_with_raw(tmp_path, "m3_changed")
    p_path = _write_prop(vault, "p-m3-changed")
    log_before = (vault / "wiki" / "LOG.md").read_bytes()

    # Mutate ordinary raw source after proposal creation
    (vault / "raw" / "x.md").write_text("completely changed\n", encoding="utf-8")

    res = validate_proposal_file(p_path, vault, apply=True)
    assert res.status == "rejected"
    assert res.message == "source_changed"
    assert audit.find_entry(vault, "p-m3-changed") is None
    assert (vault / "wiki" / "LOG.md").read_bytes() == log_before

    # Direct apply_proposal also rejects
    direct = apply_proposal(vault, json.loads(p_path.read_text(encoding="utf-8")))
    assert direct.status == "rejected"
    assert direct.message == "source_changed"
    assert (vault / "wiki" / "LOG.md").read_bytes() == log_before

    # Inbox accept rejects with source_changed and retains item
    (vault / "raw" / "x.md").write_text("actual source\n", encoding="utf-8")
    p_inb = _write_prop(vault, "p-m3-inbox", confidence=0.5)
    assert validate_proposal_file(p_inb, vault, apply=True).status == "deferred"
    (vault / "raw" / "x.md").write_text("edited before accept\n", encoding="utf-8")
    inb_res = accept_inbox(vault, "p-m3-inbox")
    assert inb_res.status == "rejected"
    assert inb_res.message == "source_changed"
    assert (vault / ".octopus-kb" / "inbox" / "p-m3-inbox.json").is_file()


def test_deleted_unledgered_source_rejected_with_source_missing(tmp_path):
    vault = _seed_with_raw(tmp_path, "m3_missing")
    p_path = _write_prop(vault, "p-m3-missing")
    log_before = (vault / "wiki" / "LOG.md").read_bytes()

    (vault / "raw" / "x.md").unlink()

    res = validate_proposal_file(p_path, vault, apply=True)
    assert res.status == "rejected"
    assert res.message == "source_missing"
    assert audit.find_entry(vault, "p-m3-missing") is None
    assert (vault / "wiki" / "LOG.md").read_bytes() == log_before

    # Escaping symlink at raw/x.md must also be rejected as source_missing
    outside = tmp_path / "outside.md"
    outside.write_text("actual source\n", encoding="utf-8")
    (vault / "raw" / "x.md").symlink_to(outside)
    sym_res = validate_proposal_file(p_path, vault, apply=True)
    assert sym_res.status == "rejected"
    assert sym_res.message == "source_missing"
    assert (vault / "wiki" / "LOG.md").read_bytes() == log_before


def test_v_probe_c2_one_image_two_placement_docx_reports_images_dropped_2_and_source_hash(
    tmp_path, capsys, monkeypatch
):
    vault = _seed_with_raw(tmp_path, "c2_docx")
    docx_path = _write_minimal_docx(tmp_path / "sample.docx", image_placements=2)
    plain_docx = _write_minimal_docx(tmp_path / "plain.docx", image_placements=0)
    expected_sha = hashlib.sha256(docx_path.read_bytes()).hexdigest()
    expected_png_sha12 = hashlib.sha256(_TINY_PNG).hexdigest()[:12]

    has_real_docx = (
        importlib.util.find_spec("markitdown") is not None
        and importlib.util.find_spec("mammoth") is not None
    )
    if not has_real_docx:
        tiny_b64 = base64.b64encode(_TINY_PNG).decode("ascii")
        _install_fake_markitdown(
            monkeypatch,
            {
                "sample.docx": (
                    f"# Sample\n\nBefore\n\n![](data:image/png;base64,{tiny_b64})\n\n"
                    f"Middle\n\n![](data:image/png;base64,{tiny_b64})\n\nAfter\n"
                ),
                "plain.docx": "# Plain\n\nText only.\n",
            },
        )

    # v0.7 I1: valid DOCX images are preserved and deduplicated (asset_count: 1, images_dropped: 0)
    rc = main(["ingest-file", str(docx_path), "--vault", str(vault)])
    captured = capsys.readouterr()
    assert rc == 0
    assert f"source_sha256: {expected_sha}" in captured.out
    assert "asset_count: 1" in captured.out
    assert "images_dropped: 0" in captured.out
    assert captured.err.strip() == ""

    output_path = Path(captured.out.splitlines()[0].strip())
    assert output_path.is_file()
    fm = _parse_frontmatter_yaml(output_path)
    assert fm["source_file"] == "sample.docx"
    assert fm["source_sha256"] == expected_sha
    assert fm["asset_count"] == 1
    assert fm["images_dropped"] == 0
    asset_file = vault / "raw" / "assets" / "sample" / f"{expected_png_sha12}.png"
    assert asset_file.read_bytes() == _TINY_PNG
    assert output_path.read_text(encoding="utf-8").count(f"![](assets/sample/{expected_png_sha12}.png)") == 2

    # Control: DOCX with zero images reports asset_count: 0, images_dropped: 0 without warning
    rc2 = main(["ingest-file", str(plain_docx), "--vault", str(vault)])
    cap2 = capsys.readouterr()
    assert rc2 == 0
    assert "asset_count: 0" in cap2.out
    assert "images_dropped: 0" in cap2.out
    assert cap2.err.strip() == ""
    out2 = Path(cap2.out.splitlines()[0].strip())
    fm2 = _parse_frontmatter_yaml(out2)
    assert fm2["asset_count"] == 0
    assert fm2["images_dropped"] == 0
    assert fm2["source_sha256"] == hashlib.sha256(plain_docx.read_bytes()).hexdigest()

    # Unpreserved placeholder coverage: malformed + oversize images report images_dropped: 2 with warning
    (vault / ".octopus-kb").mkdir(exist_ok=True)
    (vault / ".octopus-kb" / "config.toml").write_text(
        "version = 1\n\n[ingest]\nmax_image_bytes = 32\n",
        encoding="utf-8",
    )
    over_b64 = base64.b64encode(_TINY_PNG).decode("ascii")
    broken_docx = tmp_path / "broken.docx"
    broken_docx.write_bytes(b"synthetic-broken-docx")
    _install_fake_markitdown(
        monkeypatch,
        {
            "broken.docx": (
                "# Broken\n\n"
                "![Bad](data:image/png;base64,!!!not-b64!!!)\n\n"
                f"![Big](data:image/png;base64,{over_b64})\n"
            ),
        },
    )
    rc3 = main(["ingest-file", str(broken_docx), "--vault", str(vault)])
    cap3 = capsys.readouterr()
    assert rc3 == 0
    assert "asset_count: 0" in cap3.out
    assert "images_dropped: 2" in cap3.out
    assert cap3.err.strip(), "must warn when DOCX images cannot be preserved"
    out3 = Path(cap3.out.splitlines()[0].strip())
    fm3 = _parse_frontmatter_yaml(out3)
    assert fm3["asset_count"] == 0
    assert fm3["images_dropped"] == 2
    body3 = out3.read_text(encoding="utf-8")
    assert "![Bad](#image-unavailable)" in body3
    assert "![Big](#image-unavailable)" in body3


def test_f8_one_image_pdf_reports_images_dropped_unknown_with_warning(
    tmp_path, capsys, monkeypatch
):
    vault = _seed_with_raw(tmp_path, "f8_pdf")
    pdf_path = _write_minimal_one_image_pdf(tmp_path / "one-image.pdf")
    expected_sha = hashlib.sha256(pdf_path.read_bytes()).hexdigest()

    has_real_pdf = (
        importlib.util.find_spec("markitdown") is not None
        and importlib.util.find_spec("pdfplumber") is not None
    )
    if not has_real_pdf:
        _install_fake_markitdown(monkeypatch, {"one-image.pdf": ""})

    rc = main(["ingest-file", str(pdf_path), "--vault", str(vault)])
    captured = capsys.readouterr()
    assert rc == 0
    assert f"source_sha256: {expected_sha}" in captured.out
    assert "images_dropped: unknown" in captured.out
    assert captured.err.strip(), "must warn when format cannot detect dropped images"
    assert "unknown" in captured.err

    output_path = Path(captured.out.splitlines()[0].strip())
    assert output_path.is_file()
    fm = _parse_frontmatter_yaml(output_path)
    assert fm["source_file"] == "one-image.pdf"
    assert fm["source_sha256"] == expected_sha
    assert fm["images_dropped"] == "unknown"
