import zipfile

import pytest

from octopus_kb_compound.frontmatter import parse_document
from octopus_kb_compound.ingest import ingest_file
from tests.test_apply import _seed
from tests.test_v07_b2_i1_docx_images import _install_fake_markitdown, _PNG_B64, _PNG_SHA12


_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_TITLE = "设备巡检操作手册 Inspection Manual"
_HEADING = "第1章 Step 1"
_BODY = f"{_TITLE}\n\n# {_HEADING}\n"


def _paragraph(style, *runs):
    text = "".join(f"<w:r><w:t>{run}</w:t></w:r>" for run in runs)
    return f'<w:p><w:pPr><w:pStyle w:val="{style}"/></w:pPr>{text}</w:p>'


def _docx(tmp_path, paragraphs, styles=None, prefix=""):
    path = tmp_path / "manual.docx"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", (
            f'{prefix}<w:document xmlns:w="{_W}"><w:body>{paragraphs}'
            f'{_paragraph("Heading1", _HEADING)}</w:body></w:document>'
        ))
        if styles is not None:
            archive.writestr("word/styles.xml", styles)
        archive.writestr("docProps/core.xml", '<dc:title xmlns:dc="http://purl.org/dc/elements/1.1/">Stale</dc:title>')
    return path


@pytest.mark.parametrize("style", ["Title", "a3"])
def test_docx_title_before_heading(tmp_path, monkeypatch, style):
    vault = _seed(tmp_path)
    _install_fake_markitdown(monkeypatch, _BODY)
    styles = None if style == "Title" else (
        f'<w:styles xmlns:w="{_W}"><w:style w:type="paragraph" w:styleId="a3">'
        '<w:name w:val="tItLe"/></w:style></w:styles>'
    )
    title = _paragraph(style, " 设备巡检", "操作手册  Inspection  Manual ")
    source = _docx(tmp_path, _paragraph(style, "  ") + title + _paragraph(style, "Later"), styles)
    old = vault / "raw/第1章-step-1.md"
    old.write_text("previous page")
    page = ingest_file(source, vault).path
    meta, body = parse_document(page.read_text())
    assert (meta["title"], page.name) == (_TITLE, "设备巡检操作手册-inspection-manual.md")
    assert body.strip() == _BODY.strip()
    assert old.read_text() == "previous page"


@pytest.mark.parametrize(("paragraphs", "styles", "prefix"), [
    (_paragraph("Normal", _TITLE), None, ""),
    (_paragraph("Title", "x" * 201), None, ""),
    (_paragraph("Title", _TITLE), "<broken", ""),
    (_paragraph("Title", _TITLE), f'<!DOCTYPE w:styles><w:styles xmlns:w="{_W}"/>', ""),
    (_paragraph("Title", _TITLE), None, "<!DOCTYPE document>"),
    (_paragraph("Title", _TITLE), None, "oversize"),
], ids=["no-title", "long", "malformed", "styles-doctype", "document-doctype", "oversize"])
def test_docx_title_fallback(tmp_path, monkeypatch, paragraphs, styles, prefix):
    _install_fake_markitdown(monkeypatch, _BODY)
    if prefix == "oversize":
        prefix = " " * (4 * 1024 * 1024)
    page = ingest_file(_docx(tmp_path, paragraphs, styles, prefix), _seed(tmp_path)).path
    meta, _ = parse_document(page.read_text())
    assert (meta["title"], page.name) == (_HEADING, "第1章-step-1.md")


def test_docx_table_image_alt(tmp_path, monkeypatch):
    uri = f"data:image/png;base64,{_PNG_B64}"
    row = f"| 阀门 | ![a|b]({uri}) |"
    other = rf'![a\|b|c]({uri} "x|y") ![x|y](other.png)'
    _install_fake_markitdown(monkeypatch, f"# Table\n\n| Name | Image |\n| --- | --- |\n{row}\n\n{other}")
    page = ingest_file(_docx(tmp_path, ""), _seed(tmp_path)).path
    _, body = parse_document(page.read_text())
    ref = f"assets/table/{_PNG_SHA12}.png"
    saved = next(line for line in body.splitlines() if line.startswith("| 阀门"))
    assert saved == rf"| 阀门 | ![a\|b]({ref}) |"
    assert saved.replace(r"\|", "").count("|") == 3
    assert rf'![a\|b\|c]({ref} "x|y") ![x|y](other.png)' in body


def test_docx_wrapped_alt(tmp_path, monkeypatch):
    _install_fake_markitdown(monkeypatch, '![a|b](data:image/png;base64,YWJj\nZGVm "x|y")')
    page = ingest_file(_docx(tmp_path, ""), _seed(tmp_path)).path
    _, body = parse_document(page.read_text())
    assert body.strip() == r'![a\|b](#image-unavailable "x|y")'
