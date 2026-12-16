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


def test_create_page_never_rewrites_paths_and_refuses_over_255_byte_components(tmp_path: Path):
    from octopus_kb_compound.apply import apply_proposal

    vault = _seed(tmp_path / "vault")
    (vault / "raw").mkdir(exist_ok=True)
    raw = vault / "raw" / "x.md"
    raw.write_text("# Long Source\n\nContent.\n", encoding="utf-8")
    raw_sha = hashlib.sha256(raw.read_bytes()).hexdigest()

    cjk_stem = "识" * 100
    assert len(cjk_stem.encode("utf-8")) == 300
    long_rel = f"wiki/concepts/{cjk_stem}.md"

    # 1. propose_from_raw preserves the model's path verbatim (never rewrites apply-time paths)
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
    assert prop_data["operations"][0]["path"] == long_rel

    # 2. Validation and apply refuse any component > 255 UTF-8 bytes as path_component_too_long:<path>
    dry = validate_proposal_file(prop_path, vault, apply=False)
    assert dry.status == "rejected_write_boundary"
    assert dry.message == f"path_component_too_long:{long_rel}"
    applied = validate_proposal_file(prop_path, vault, apply=True)
    assert applied.status == "rejected_write_boundary"
    assert applied.message == f"path_component_too_long:{long_rel}"
    assert not (vault / "wiki" / "concepts").exists()

    # Overlong parent directory component (>255 ASCII bytes) also refuses cleanly without ENAMETOOLONG
    long_dir_rel = f"wiki/{'d' * 260}/page.md"
    dir_prop = _append_log_proposal("p-long-dir")
    dir_prop["source"]["sha256"] = raw_sha
    dir_prop["operations"] = [
        {
            "op": "create_page",
            "path": long_dir_rel,
            "frontmatter": {
                "title": "Long Dir",
                "type": "concept",
                "role": "concept",
                "lang": "en",
                "layer": "wiki",
                "summary": "Overlong directory component.",
            },
            "body": "# Long Dir\n",
            "rationale": "r",
            "confidence": 1.0,
            "source_span": {"path": "raw/x.md", "start_line": 1, "end_line": 1},
        }
    ]
    dir_res = apply_proposal(vault, dir_prop)
    assert dir_res.status == "rejected_write_boundary"
    assert dir_res.message == f"path_component_too_long:{long_dir_rel}"

    # 3. 140-byte path (<=255 bytes) is NOT rewritten: create + add_alias/append_log pair acts on the exact path
    for kind in ("alias", "append_log"):
        pair_vault = _seed(tmp_path / f"pair-{kind}")
        (pair_vault / "raw").mkdir(exist_ok=True)
        (pair_vault / "raw" / "x.md").write_text("source\n", encoding="utf-8")
        pair_rel = f"wiki/concepts/{'z' * 140}.md"
        pair_prop = _append_log_proposal(f"p-pair-{kind}")
        pair_prop["source"]["sha256"] = hashlib.sha256((pair_vault / "raw" / "x.md").read_bytes()).hexdigest()
        create_op = {
            "op": "create_page",
            "path": pair_rel,
            "frontmatter": {
                "title": "Pair Topic",
                "type": "concept",
                "role": "concept",
                "lang": "en",
                "layer": "wiki",
                "summary": "Pair summary.",
            },
            "body": "# Pair Topic\n",
            "rationale": "r",
            "confidence": 1.0,
            "source_span": {"path": "raw/x.md", "start_line": 1, "end_line": 1},
        }
        second_op = (
            {
                "op": "add_alias",
                "target_page": pair_rel,
                "alias": "pair-alias",
                "rationale": "known",
                "confidence": 0.95,
            }
            if kind == "alias"
            else dict(pair_prop["operations"][0], path=pair_rel)
        )
        pair_prop["operations"] = [create_op, second_op]
        pair_res = apply_proposal(pair_vault, pair_prop)
        assert pair_res.status == "applied", (kind, pair_res)
        created_files = list((pair_vault / "wiki" / "concepts").iterdir())
        assert [f.name for f in created_files] == [f"{'z' * 140}.md"]
        text = (pair_vault / pair_rel).read_text(encoding="utf-8")
        assert ("pair-alias" if kind == "alias" else "hello") in text

        # Re-submitting the same pair against the now-existing 140-byte file MUST reject without modifying it
        before_bytes = (pair_vault / pair_rel).read_bytes()
        dup_prop = dict(pair_prop, id=f"p-dup-{kind}")
        dup_res = apply_proposal(pair_vault, dup_prop)
        assert dup_res.status == "rejected", (kind, dup_res)
        assert (pair_vault / pair_rel).read_bytes() == before_bytes
        assert len(list((pair_vault / "wiki" / "concepts").iterdir())) == 1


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
    seen_limits: list[int | None] = []

    def spy_convert(file_path: str, *, max_file_bytes: int | None = None):
        nonlocal convert_calls
        convert_calls += 1
        seen_limits.append(max_file_bytes)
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

    # Exact-limit file is allowed and configured limit is forwarded to conversion
    rc_ok = main(["ingest-file", str(ok_file), "--vault", str(vault)])
    captured_ok = capsys.readouterr()
    assert rc_ok == 0, captured_ok.err
    assert convert_calls == 1
    assert seen_limits == [128]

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


def test_s5_ingest_file_forwards_raised_max_file_bytes_above_64_mib(tmp_path: Path, monkeypatch, capsys):
    import sys
    import types

    vault = _seed(tmp_path / "vault")
    (vault / ".octopus-kb").mkdir(exist_ok=True)
    (vault / ".octopus-kb" / "config.toml").write_text(
        "version = 1\n[ingest]\nmax_file_bytes = 70000000\n",
        encoding="utf-8",
    )
    large_file = tmp_path / "large.txt"
    with large_file.open("wb") as stream:
        stream.truncate(67_108_865)

    class _FakeResult:
        text_content = "# Large Doc\n\nBody.\n"

    class _FakeMarkItDown:
        def convert(self, _path: str):
            return _FakeResult()

    fake_mod = types.ModuleType("markitdown")
    fake_mod.MarkItDown = _FakeMarkItDown
    monkeypatch.setitem(sys.modules, "markitdown", fake_mod)

    rc = main(["ingest-file", str(large_file), "--vault", str(vault)])
    captured = capsys.readouterr()
    assert rc == 0, captured.err
    assert "ingest_file_too_large" not in captured.err


def test_s9_headingless_long_url_hashes_full_source_slug_once(tmp_path: Path):
    vault = _seed(tmp_path / "vault")
    url = "https://example.org/" + "a" * 200
    full_slug = ingest._raw_slugify("example.org-" + "a" * 200)
    expected_digest = hashlib.sha256(full_slug.encode("utf-8")).hexdigest()[:8]

    p1 = ingest.generate_raw_page(
        "body without heading",
        {"source_url": url, "ingest_method": "test"},
        vault / "raw",
        vault=vault,
    )
    p2 = ingest.generate_raw_page(
        "second body without heading",
        {"source_url": url, "ingest_method": "test"},
        vault / "raw",
        vault=vault,
    )
    assert len(p1.name.encode("utf-8")) <= 120
    assert len(p2.name.encode("utf-8")) <= 120
    assert p1.stem.endswith(f"-{expected_digest}"), p1.name
    assert p2.stem.endswith(f"-{expected_digest}-2"), p2.name
