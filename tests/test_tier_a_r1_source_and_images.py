"""Tier A round-1 regression tests for B9–B10:
- B9: primary proposal.source is checked independently of managed operation spans (no lineage.py edit)
- B10: DOCX truncated data-URI image counting is independent of bracketed alt text
"""

from __future__ import annotations

import hashlib
import importlib.util
import sys
import types
import zipfile
from pathlib import Path

import yaml

import octopus_kb_compound.apply as a
from octopus_kb_compound.cli import main
from octopus_kb_compound.ingest import convert_file_to_markdown
from octopus_kb_compound.lineage import write_lineage
from tests.test_a2_create_and_write_containment import _create_op
from tests.test_apply import _RAW_SOURCE_BYTES, _append_log_proposal, _seed, _write_proposal
from tests.test_phase2a_lineage import NOW, _activate_partial, _seed_wiki, world  # noqa: F401


FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


# --- B9: primary source classified independently ---


def test_mixed(world):  # noqa: F811
    v, reviewer, _ = world
    _seed_wiki(v)
    b, _, page = _activate_partial(v, reviewer)
    p = _append_log_proposal()
    p["operations"] = [_create_op("wiki/Fresh.md")]
    p["operations"][0]["source_span"]["path"] = page

    assert not (v / "raw" / "x.md").exists()
    assert write_lineage(v, p) is not None

    # Primary source raw/x.md is missing -> must reject with source_missing even though span is managed+approved
    missing = a.validate_proposal_file(
        _write_proposal(v, p), v, apply=True, approval=b["approval"], now=NOW
    )
    assert missing.status == "rejected"
    assert missing.message == "source_missing"
    assert not (v / "wiki" / "Fresh.md").exists()

    # Primary source exists but sha256 disagrees -> must reject with source_changed
    (v / "raw").mkdir(exist_ok=True)
    (v / "raw" / "x.md").write_bytes(b"tampered primary source\n")
    changed = a.validate_proposal_file(
        _write_proposal(v, p), v, apply=True, approval=b["approval"], now=NOW
    )
    assert changed.status == "rejected"
    assert changed.message == "source_changed"
    assert not (v / "wiki" / "Fresh.md").exists()

    # Control: primary source matches recorded sha256 -> succeeds
    (v / "raw" / "x.md").write_bytes(_RAW_SOURCE_BYTES)
    ok = a.validate_proposal_file(
        _write_proposal(v, p), v, apply=True, approval=b["approval"], now=NOW
    )
    assert ok.status == "applied"
    assert (v / "wiki" / "Fresh.md").is_file()


# --- B10: DOCX image loss count independent of alt text ---


def test_docx_bracketed_alt_text_reports_images_dropped_2(tmp_path, capsys, monkeypatch):
    fixture = FIXTURES_DIR / "alt.docx"
    assert fixture.is_file()
    with zipfile.ZipFile(fixture) as zf:
        doc_xml = zf.read("word/document.xml").decode("utf-8")
        png_bytes = zf.read("word/media/image1.png")
    assert doc_xml.count("Fig [1] chart") == 2
    png_sha12 = hashlib.sha256(png_bytes).hexdigest()[:12]

    has_real_docx = (
        importlib.util.find_spec("markitdown") is not None
        and importlib.util.find_spec("mammoth") is not None
    )
    if not has_real_docx:
        import base64

        tiny_b64 = base64.b64encode(png_bytes).decode("ascii")
        fake_mod = types.ModuleType("markitdown")

        class FakeMarkItDown:
            def convert(self, file_path: str, **kwargs):
                return types.SimpleNamespace(
                    text_content=(
                        f"# Sample\n\nBefore\n\n![Fig [1] chart](data:image/png;base64,{tiny_b64})\n\n"
                        f"Middle\n\n![Fig [1] chart](data:image/png;base64,{tiny_b64})\n\nAfter"
                    )
                )

        fake_mod.MarkItDown = FakeMarkItDown
        monkeypatch.setitem(sys.modules, "markitdown", fake_mod)

    body, meta = convert_file_to_markdown(str(fixture))
    assert "![Fig [1] chart](data:image/png;base64," in body
    assert meta["source_sha256"] == hashlib.sha256(fixture.read_bytes()).hexdigest()

    # v0.7 I1: bracketed alt text images are preserved and deduplicated (asset_count == 1, images_dropped == 0)
    vault = _seed(tmp_path)
    rc = main(["ingest-file", str(fixture), "--vault", str(vault)])
    captured = capsys.readouterr()
    assert rc == 0
    assert "asset_count: 1" in captured.out
    assert "images_dropped: 0" in captured.out
    assert captured.err.strip() == ""

    output_path = Path(captured.out.splitlines()[0].strip())
    text = output_path.read_text(encoding="utf-8")
    fm = yaml.safe_load(text.split("---\n", 2)[1])
    assert fm["asset_count"] == 1
    assert fm["images_dropped"] == 0
    assert text.count(f"![Fig [1] chart](assets/sample/{png_sha12}.png)") == 2
    assert (vault / "raw" / "assets" / "sample" / f"{png_sha12}.png").read_bytes() == png_bytes

    # Bracketed alt text with malformed base64 still becomes placeholder and reports images_dropped: 2
    fake_mod_bad = types.ModuleType("markitdown")

    class BadMarkItDown:
        def convert(self, file_path: str, **kwargs):
            return types.SimpleNamespace(
                text_content=(
                    "# Bad Alt\n\nBefore\n\n![Fig [1] chart](data:image/png;base64,!!!)\n\n"
                    "Middle\n\n![Fig [1] chart](data:image/png;base64...)\n\nAfter"
                )
            )

    fake_mod_bad.MarkItDown = BadMarkItDown
    monkeypatch.setitem(sys.modules, "markitdown", fake_mod_bad)
    rc_bad = main(["ingest-file", str(fixture), "--vault", str(vault)])
    cap_bad = capsys.readouterr()
    assert rc_bad == 0
    assert "images_dropped: 2" in cap_bad.out
    assert cap_bad.err.strip() != ""
    bad_out = Path(cap_bad.out.splitlines()[0].strip())
    bad_text = bad_out.read_text(encoding="utf-8")
    assert bad_text.count("![Fig [1] chart](#image-unavailable)") == 2
