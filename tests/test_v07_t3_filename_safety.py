"""T3 RED-first tests: 120-byte UTF-8 filename capping and ingest-file size limit."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from octopus_kb_compound import ingest, llm
from octopus_kb_compound.apply import validate_proposal_file
from octopus_kb_compound.cli import main
from octopus_kb_compound.config import ConfigError, load_config
from octopus_kb_compound.frontmatter import parse_document
from octopus_kb_compound.propose import propose_from_raw
from tests.test_apply import _append_log_proposal, _seed


def test_slug_and_ingest_filename_cap_for_300_byte_cjk_title(tmp_path: Path):
    from octopus_kb_compound.filenames import MAX_FILENAME_BYTES, cap_filename, cap_page_path, cap_utf8_slug

    assert MAX_FILENAME_BYTES == 120

    # Short names stay unchanged
    assert cap_utf8_slug("short-name") == "short-name"
    assert cap_utf8_slug("知识库架构设计") == "知识库架构设计"
    assert cap_filename("wiki-short.md") == "wiki-short.md"
    assert cap_page_path("wiki/concepts/RAG Operations.md") == "wiki/concepts/RAG Operations.md"

    # 300-byte CJK title (100 chars * 3 UTF-8 bytes)
    cjk_title_a = "知" * 99 + "甲"
    cjk_title_b = "知" * 99 + "乙"
    assert len(cjk_title_a.encode("utf-8")) == 300

    digest_a = hashlib.sha256(cjk_title_a.encode("utf-8")).hexdigest()[:8]
    digest_b = hashlib.sha256(cjk_title_b.encode("utf-8")).hexdigest()[:8]
    assert digest_a != digest_b

    capped_slug = cap_utf8_slug(cjk_title_a)
    assert len(capped_slug.encode("utf-8")) <= 120
    assert capped_slug.endswith(f"-{digest_a}")
    assert capped_slug.startswith("知")

    vault = tmp_path / "vault"
    (vault / "raw").mkdir(parents=True)
    out_a = ingest.generate_raw_page(
        f"# {cjk_title_a}\n\nBody A.\n",
        {"title": cjk_title_a, "ingest_method": "test"},
        vault / "raw",
        lang="zh",
        vault=vault,
    )
    out_b = ingest.generate_raw_page(
        f"# {cjk_title_b}\n\nBody B.\n",
        {"title": cjk_title_b, "ingest_method": "test"},
        vault / "raw",
        lang="zh",
        vault=vault,
    )
    out_a2 = ingest.generate_raw_page(
        f"# {cjk_title_a}\n\nBody A second copy.\n",
        {"title": cjk_title_a, "ingest_method": "test"},
        vault / "raw",
        lang="zh",
        vault=vault,
    )

    for out in (out_a, out_b, out_a2):
        assert len(out.name.encode("utf-8")) <= 120
        assert out.suffix == ".md"
    assert out_a.stem.endswith(f"-{digest_a}")
    assert out_b.stem.endswith(f"-{digest_b}")
    assert out_a != out_b
    assert out_a2 != out_a
    # Full title is preserved in frontmatter even though filename is capped
    fm, _ = parse_document(out_a.read_text(encoding="utf-8"))
    assert fm["title"] == cjk_title_a

    # Very long URL fallback slug is also capped
    long_url_slug = ingest._slug_from_url("https://example.com/" + "segment-" * 30)
    assert len(long_url_slug.encode("utf-8")) <= 120


def test_create_page_caps_300_byte_cjk_filename_in_propose_and_apply(tmp_path: Path):
    vault = _seed(tmp_path / "vault")
    (vault / "raw").mkdir(exist_ok=True)
    raw = vault / "raw" / "x.md"
    raw.write_text("# Long Source\n\nContent.\n", encoding="utf-8")

    cjk_stem = "识" * 100
    assert len(cjk_stem.encode("utf-8")) == 300
    expected_hash = hashlib.sha256(cjk_stem.encode("utf-8")).hexdigest()[:8]
    long_rel = f"wiki/concepts/{cjk_stem}.md"

    # 1. Via propose_from_raw (stub transport)
    def stub_transport(method, url, headers, body, timeout):
        payload = {
            "created_at": "2026-12-16T00:00:00Z",
            "operations": [
                {
                    "op": "create_page",
                    "path": long_rel,
                    "frontmatter": {
                        "title": cjk_stem,
                        "type": "concept",
                        "role": "concept",
                        "lang": "zh",
                        "layer": "wiki",
                        "summary": "Long CJK concept page.",
                    },
                    "body": "# Long\n",
                    "rationale": "r",
                    "confidence": 1.0,
                    "source_span": {"path": "raw/x.md", "start_line": 1, "end_line": 1},
                }
            ],
        }
        return 200, {"model": body["model"], "choices": [{"message": {"content": json.dumps(payload)}}]}

    with patch.object(llm, "_default_transport", lambda: stub_transport):
        proposed = propose_from_raw(raw, vault)

    prop_path = vault / proposed.path
    prop_data = json.loads(prop_path.read_text(encoding="utf-8"))
    capped_rel = prop_data["operations"][0]["path"]
    assert capped_rel.startswith("wiki/concepts/")
    assert capped_rel.endswith(f"-{expected_hash}.md")
    assert len(Path(capped_rel).name.encode("utf-8")) <= 120

    # Apply the proposed create_page
    res = validate_proposal_file(prop_path, vault, apply=True)
    assert res.status == "applied"
    assert (vault / capped_rel).is_file()

    # 2. Direct validate/apply with uncapped 300-byte path maps to same capped path and detects existing target
    direct_prop = _append_log_proposal("p-direct-cjk")
    direct_prop["source"]["sha256"] = hashlib.sha256(raw.read_bytes()).hexdigest()
    direct_prop["operations"] = [
        {
            "op": "create_page",
            "path": long_rel,
            "frontmatter": {
                "title": "Different Title",
                "type": "concept",
                "role": "concept",
                "lang": "zh",
                "layer": "wiki",
                "summary": "Should collide on capped path.",
            },
            "body": "# Collide\n",
            "rationale": "r",
            "confidence": 1.0,
            "source_span": {"path": "raw/x.md", "start_line": 1, "end_line": 1},
        }
    ]
    direct_path = vault / ".octopus-kb" / "proposals" / "p-direct-cjk.json"
    direct_path.write_text(json.dumps(direct_prop), encoding="utf-8")
    dup_res = validate_proposal_file(direct_path, vault, apply=False)
    assert dup_res.status == "rejected"


def test_ingest_file_size_limit_from_config_and_default_64_mib(tmp_path: Path, monkeypatch, capsys):
    vault = tmp_path / "vault"
    vault.mkdir()

    # Default limit is 64 MiB
    default_cfg = load_config(vault)
    assert default_cfg.ingest.max_file_bytes == 64 * 1024 * 1024

    # Custom limit in .octopus-kb/config.toml
    (vault / ".octopus-kb").mkdir()
    (vault / ".octopus-kb" / "config.toml").write_text(
        "version = 1\n\n[ingest]\nmax_file_bytes = 128\n",
        encoding="utf-8",
    )
    custom_cfg = load_config(vault)
    assert custom_cfg.ingest.max_file_bytes == 128

    big_file = tmp_path / "big.docx"
    big_file.write_bytes(b"x" * 200)
    ok_file = tmp_path / "ok.docx"
    ok_file.write_bytes(b"y" * 128)

    convert_calls = 0

    def spy_convert(file_path: str):
        nonlocal convert_calls
        convert_calls += 1
        return "# Converted\n\nBody.\n", {
            "title": "Converted",
            "source_file": Path(file_path).name,
            "original_format": "docx",
            "ingest_method": "markitdown",
            "images_dropped": 0,
        }

    monkeypatch.setattr(ingest, "convert_file_to_markdown", spy_convert)

    # Larger file refuses BEFORE conversion
    rc = main(["ingest-file", str(big_file), "--vault", str(vault)])
    captured = capsys.readouterr()
    assert rc == 2
    assert "ingest_file_too_large:200>128" in captured.err
    assert convert_calls == 0
    assert not (vault / "raw").exists()

    # Exact-limit file is allowed
    rc_ok = main(["ingest-file", str(ok_file), "--vault", str(vault)])
    captured_ok = capsys.readouterr()
    assert rc_ok == 0, captured_ok.err
    assert convert_calls == 1

    # Invalid config values raise ConfigError
    for bad in ("0", "-10", '"128"', "true"):
        (vault / ".octopus-kb" / "config.toml").write_text(
            f"version = 1\n\n[ingest]\nmax_file_bytes = {bad}\n",
            encoding="utf-8",
        )
        with pytest.raises(ConfigError):
            load_config(vault)


def test_convert_file_to_markdown_direct_size_guard_before_markitdown(tmp_path: Path):
    big = tmp_path / "direct.pdf"
    big.write_bytes(b"z" * 300)
    with pytest.raises(ValueError, match=r"ingest_file_too_large:300>100"):
        ingest.convert_file_to_markdown(str(big), max_file_bytes=100)


def test_readme_and_changelog_document_filename_cap_and_size_limit():
    repo_root = Path(__file__).resolve().parents[1]
    readme = (repo_root / "README.md").read_text(encoding="utf-8")
    changelog = (repo_root / "CHANGELOG.md").read_text(encoding="utf-8")

    assert "120" in readme and "max_file_bytes" in readme and "ingest_file_too_large" in readme
    assert "64 MiB" in readme or "67108864" in readme
    assert "120" in changelog and "max_file_bytes" in changelog and "ingest_file_too_large" in changelog
