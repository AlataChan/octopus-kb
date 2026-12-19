"""v0.7 batch 3 S2 (T5) tests: R14.2 neighbors, R14.3 MCP profile, R14.4a drift, R14.4b eval corpus, M1 migration."""

from __future__ import annotations

import json
import warnings
from pathlib import Path

import pytest
import yaml

from octopus_kb_compound import cli, migrate, neighbors
from octopus_kb_compound.eval import drift, runner, tasks
from octopus_kb_compound.frontmatter import parse_document
from octopus_kb_compound.resolver import VaultRootError
from octopus_kb_compound.schema import validate_frontmatter
from octopus_kb_mcp import tools as mcp_tools
from tests.test_phase1c_controls import _ACCOUNTING, _install_transport

REPO_ROOT = Path(__file__).resolve().parents[1]


# --- R14.2: compute_neighbors & MCP kb_neighbors path normalization ---


def _seed_neighbors_vault(vault: Path) -> Path:
    (vault / "wiki").mkdir(parents=True)
    (vault / "AGENTS.md").write_text("# Schema\n", encoding="utf-8")
    (vault / "wiki" / "INDEX.md").write_text("# Index\n- [[A]]\n", encoding="utf-8")
    (vault / "wiki" / "LOG.md").write_text("# Log\n", encoding="utf-8")
    page_a = vault / "wiki" / "A.md"
    page_a.write_text(
        '---\ntitle: "A"\ntype: concept\nlang: en\nrole: concept\nlayer: wiki\n'
        'summary: "Page A."\n---\nSee [[B]].\n',
        encoding="utf-8",
    )
    (vault / "wiki" / "B.md").write_text(
        '---\ntitle: "B"\ntype: concept\nlang: en\nrole: concept\nlayer: wiki\n'
        'summary: "Page B."\n---\nBody B.\n',
        encoding="utf-8",
    )
    return page_a


def test_r14_2_neighbors_accepts_dot_slash_absolute_and_relative_vault_and_refuses_outside(
    tmp_path, monkeypatch
):
    vault = tmp_path / "rel-vault"
    page_a = _seed_neighbors_vault(vault)
    outside = tmp_path / "outside.md"
    outside.write_text("# Outside\n", encoding="utf-8")
    (vault / "wiki" / "escape.md").symlink_to(outside)

    # 1. ./wiki/A.md and absolute path inside vault via library & MCP
    for candidate in ("wiki/A.md", "./wiki/A.md", str(page_a.resolve())):
        res = neighbors.compute_neighbors(candidate, vault)
        assert res.page == "wiki/A.md"
        assert res.outbound == [{"path": "wiki/B.md", "via": "wikilink"}]
        mcp_res = mcp_tools.neighbors(vault, candidate)
        assert mcp_res["page"] == "wiki/A.md"

    # 2. Relative vault path works for clean, ./, and absolute page paths
    monkeypatch.chdir(tmp_path)
    rel_vault = Path("rel-vault")
    for candidate in ("wiki/A.md", "./wiki/A.md", str(page_a.resolve())):
        res = neighbors.compute_neighbors(candidate, rel_vault)
        assert res.page == "wiki/A.md"

    # 3. Outside-vault paths (traversal, absolute outside, escaping symlink) are refused
    for bad in ("../outside.md", str(outside.resolve()), "wiki/escape.md"):
        with pytest.raises(VaultRootError):
            neighbors.compute_neighbors(bad, vault)
        with pytest.raises(VaultRootError):
            mcp_tools.neighbors(vault, bad)

    # 4. Missing page inside vault still raises ValueError
    with pytest.raises(ValueError, match="Page not found"):
        neighbors.compute_neighbors("./wiki/Missing.md", vault)


# --- R14.3: MCP kb_propose accepts configured profile name, keeps {} / None default, refuses non-empty dict ---


def test_r14_3_mcp_propose_accepts_profile_name_and_refuses_non_empty_object(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    (vault / "raw").mkdir(parents=True)
    (vault / "wiki").mkdir(parents=True)
    (vault / "AGENTS.md").write_text("# Schema\n", encoding="utf-8")
    (vault / "wiki" / "INDEX.md").write_text("# Index\n", encoding="utf-8")
    (vault / "wiki" / "LOG.md").write_text("# Log\n", encoding="utf-8")
    raw = vault / "raw" / "note.md"
    raw.write_text("# Note\n\nBody.\n", encoding="utf-8")

    cfg = vault / ".octopus-kb" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        'version = 1\n'
        '[llm]\n'
        'default_profile = "def"\n'
        '[llm.profiles.def]\n'
        'base_url = "http://localhost:11434/v1"\n'
        'model = "qwen2.5:7b-instruct"\n'
        '[llm.profiles.alt]\n'
        'base_url = "http://127.0.0.1:11434/v1"\n'
        'model = "qwen2.5:14b-instruct"\n',
        encoding="utf-8",
    )

    def _resp(model_name: str) -> bytes:
        payload = {
            "operations": [
                {
                    "op": "append_log",
                    "path": "wiki/LOG.md",
                    "entry": f"2026-12-19: {model_name}",
                    "rationale": "r",
                    "confidence": 1.0,
                }
            ]
        }
        return json.dumps(
            {"choices": [{"message": {"content": json.dumps(payload)}}], "model": model_name, "usage": {}}
        ).encode("utf-8")

    calls = _install_transport(
        monkeypatch,
        [_resp("qwen2.5:7b-instruct"), _resp("qwen2.5:14b-instruct")],
    )
    monkeypatch.setenv(
        "OCTOPUS_KB_MODEL_POLICY",
        json.dumps(
            {
                "endpoints": [
                    {
                        "name": "def",
                        "base_url": "http://localhost:11434/v1",
                        "model": "qwen2.5:7b-instruct",
                        "accounting": _ACCOUNTING,
                    },
                    {
                        "name": "alt",
                        "base_url": "http://127.0.0.1:11434/v1",
                        "model": "qwen2.5:14b-instruct",
                        "accounting": _ACCOUNTING,
                    },
                ]
            }
        ),
    )

    # None and {} use the default profile
    res_none = mcp_tools.propose(vault, "raw/note.md", profile=None)
    res_empty = mcp_tools.propose(vault, "raw/note.md", profile={})
    assert res_none["proposal_id"] == res_empty["proposal_id"]
    assert res_empty.get("replayed") is True
    assert len(calls) == 1

    # String profile name selects configured profile "alt"
    res_alt = mcp_tools.propose(vault, "raw/note.md", profile="alt")
    assert res_alt["proposal_id"] != res_none["proposal_id"]
    saved_alt = json.loads((vault / res_alt["path"]).read_text(encoding="utf-8"))
    assert saved_alt["produced_by"]["provider_profile"] == "alt"
    assert saved_alt["produced_by"]["model"] == "qwen2.5:14b-instruct"
    assert len(calls) == 2

    # Non-empty dict, empty string, and invalid types are refused
    for bad in ({"base_url": "https://evil.invalid/v1"}, "", "   ", 123, ["alt"]):
        with pytest.raises(ValueError):
            mcp_tools.propose(vault, "raw/note.md", profile=bad)  # type: ignore[arg-type]


# --- R14.4a: eval drift status filtering & source-path containment ---


def test_r14_4a_drift_counts_only_applied_warns_malformed_and_refuses_outside_source(tmp_path):
    vault = tmp_path / "vault"
    audit_dir = vault / ".octopus-kb" / "audit"
    raw_dir = vault / "raw"
    audit_dir.mkdir(parents=True)
    raw_dir.mkdir(parents=True)

    changed_raw = raw_dir / "changed.md"
    changed_raw.write_text("new content\n", encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("outside secret\n", encoding="utf-8")
    (raw_dir / "escape.md").symlink_to(outside)

    old_sha = "0" * 64

    def _write_audit(name: str, status_obj, page: str, src_path: str = "raw/changed.md"):
        entry: dict = {
            "proposal_id": name,
            "source": {"kind": "raw_file", "path": src_path, "sha256": old_sha},
            "applied_pages": [page],
        }
        if status_obj is not _OMIT:
            entry["status"] = status_obj
        (audit_dir / f"{name}.json").write_text(json.dumps(entry), encoding="utf-8")

    _OMIT = object()
    _write_audit("01-applied", "applied", "wiki/real-stale.md")
    _write_audit("02-pending", "pending", "wiki/from-pending.md")
    _write_audit("03-rolled-back", "rolled_back", "wiki/from-rolled-back.md")
    _write_audit("04-conflicts", "rolled_back_with_conflicts", "wiki/from-conflicts.md")
    _write_audit("05-no-status", _OMIT, "wiki/from-missing-status.md")
    _write_audit("06-unknown-status", "bogus", "wiki/from-unknown-status.md")
    _write_audit("07-escape-rel", "applied", "wiki/from-escape-rel.md", src_path="../outside.md")
    _write_audit("08-escape-abs", "applied", "wiki/from-escape-abs.md", src_path=str(outside.resolve()))
    _write_audit("09-escape-sym", "applied", "wiki/from-escape-sym.md", src_path="raw/escape.md")

    # Verify outside file is never read by drift detection (make it unreadable or verify via monkeypatch).
    read_paths: list[Path] = []
    orig_read_bytes = Path.read_bytes

    def spy_read_bytes(self: Path):
        read_paths.append(self.resolve())
        return orig_read_bytes(self)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(Path, "read_bytes", spy_read_bytes)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            stale = drift.compute_stale_pages(vault)

    assert stale == ["wiki/real-stale.md"]
    assert outside.resolve() not in read_paths
    warning_msgs = [str(w.message) for w in caught]
    # Warnings emitted for missing status, unknown status, and outside-vault paths.
    assert any("05-no-status" in m for m in warning_msgs)
    assert any("06-unknown-status" in m for m in warning_msgs)
    assert any("07-escape-rel" in m for m in warning_msgs)
    assert any("08-escape-abs" in m for m in warning_msgs)
    assert any("09-escape-sym" in m for m in warning_msgs)
    # Normal non-applied statuses (pending / rolled_back / rolled_back_with_conflicts) do NOT warn.
    assert not any("02-pending" in m or "03-rolled-back" in m or "04-conflicts" in m for m in warning_msgs)


# --- R14.4b: eval relative corpus resolution & byte-identical baseline summary ---


def test_r14_4b_eval_corpus_resolves_suite_dir_then_cwd_and_keeps_baseline_summary_identical(
    tmp_path, monkeypatch
):
    shipped_yaml = REPO_ROOT / "eval" / "tasks.yaml"
    raw_doc = yaml.safe_load(shipped_yaml.read_text(encoding="utf-8"))
    assert raw_doc["corpus"] == "corpora/small-vault"

    # 1. Running from an unrelated working directory succeeds via suite-dir resolution!
    other_cwd = tmp_path / "elsewhere"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)
    out_elsewhere = tmp_path / "out-elsewhere"
    res_elsewhere = runner.run_suite(shipped_yaml, out_elsewhere)
    assert res_elsewhere["summary_path"].is_file()

    # 2. Suite dir takes precedence over cwd when both have a matching relative directory.
    suite_dir = tmp_path / "suite_a"
    suite_corpus = suite_dir / "my-corpus"
    cwd_corpus = other_cwd / "my-corpus"
    suite_corpus.mkdir(parents=True)
    cwd_corpus.mkdir(parents=True)
    suite_file = suite_dir / "tasks.yaml"
    suite_file.write_text(
        "version: 1\ncorpus: my-corpus\ntasks:\n"
        "  - id: t1\n    type: fact_lookup\n    query: x\n    expected:\n      canonical_path: a.md\n",
        encoding="utf-8",
    )
    loaded = tasks.load_task_suite(suite_file)
    assert loaded.corpus == suite_corpus.resolve()

    # 3. Missing relative corpus fails with EvalError listing BOTH tried paths.
    missing_suite = suite_dir / "missing.yaml"
    missing_suite.write_text(
        "version: 1\ncorpus: does/not/exist\ntasks:\n"
        "  - id: t1\n    type: fact_lookup\n    query: x\n    expected:\n      canonical_path: a.md\n",
        encoding="utf-8",
    )
    with pytest.raises(tasks.EvalError) as exc:
        tasks.load_task_suite(missing_suite)
    err_msg = str(exc.value)
    assert str((suite_dir / "does/not/exist").resolve()) in err_msg
    assert str((other_cwd / "does/not/exist").resolve()) in err_msg

    # 4. Running from repository root produces byte-identical summary.md to committed baseline!
    monkeypatch.chdir(REPO_ROOT)
    out_root = tmp_path / "out-root"
    res_root = runner.run_suite(Path("eval/tasks.yaml"), out_root)
    baseline = (REPO_ROOT / "eval" / "runs" / "2026-04-18-baseline" / "summary.md").read_bytes()
    assert res_root["summary_path"].read_bytes() == baseline


# --- M1: inspect-vault & normalize-vault (exclude_globs, raw/, lang/--lang, summary, schema, byte-identical existing) ---


@pytest.mark.parametrize("in_place", [False, True])
def test_m1_migration_respects_excludes_raw_meta_lang_summary_and_passes_schema(tmp_path, in_place):
    vault = tmp_path / "vault"
    (vault / "raw").mkdir(parents=True)
    (vault / "wiki").mkdir(parents=True)
    (vault / "private").mkdir(parents=True)

    # Exclude private/* and AGENTS.md
    (vault / ".octopus-kb.yml").write_text(
        'exclude_globs:\n  - "private/*"\n  - "AGENTS.md"\n',
        encoding="utf-8",
    )
    # Excluded file with broken frontmatter must never be inspected, copied, or written.
    excluded_file = vault / "private" / "skip.md"
    excluded_file.write_text("---\nbroken: [unclosed\n", encoding="utf-8")

    # Chinese raw file (no frontmatter, long first prose line > 160 chars)
    long_zh = "这是一段关于知识库架构设计与长期维护方案的中文正文说明，" + ("内容" * 90)
    (vault / "raw" / "zh-doc.md").write_text(f"# 知识库文档\n\n{long_zh}\n\n第二段。\n", encoding="utf-8")

    # English wiki note (no frontmatter, heading only -> summary falls back to title)
    (vault / "wiki" / "heading-only.md").write_text("# Heading Only\n", encoding="utf-8")

    # English note with prose
    (vault / "wiki" / "en-note.md").write_text(
        "# English Title\n\n```python\ncode_not_prose = 1\n```\n\nFirst English prose line here.\n",
        encoding="utf-8",
    )

    # Pre-existing frontmatter page (with comment & custom formatting) MUST stay byte-identical!
    existing_bytes = (
        b"---\n"
        b"# keep this comment\n"
        b"title: 'Keep Me'\n"
        b"type: concept\n"
        b"lang: en\n"
        b"role: concept\n"
        b"layer: wiki\n"
        b"summary: 'Untouched summary.'\n"
        b"---\n\n"
        b"Existing body.\n"
    )
    (vault / "wiki" / "keep.md").write_bytes(existing_bytes)

    # 1. inspect_vault_for_migration honors exclude_globs (including excluded AGENTS.md)
    inspected = migrate.inspect_vault_for_migration(vault)
    assert inspected.parse_failures == []
    assert "AGENTS.md" not in inspected.missing_files
    assert inspected.missing_files == ["wiki/INDEX.md", "wiki/LOG.md"]
    assert "private/skip.md" not in inspected.pages_missing_frontmatter
    assert "wiki/keep.md" not in inspected.pages_missing_frontmatter

    # 2. normalize_vault (staged or in-place)
    report = migrate.normalize_vault(vault, apply=True, in_place=in_place)
    target_root = vault if in_place else Path(report.staging_dir)

    # Excluded files not copied to staging and excluded AGENTS.md not created
    if not in_place:
        assert not (target_root / "private" / "skip.md").exists()
    assert not (target_root / "AGENTS.md").exists()

    # Existing frontmatter stays byte-identical
    assert (target_root / "wiki" / "keep.md").read_bytes() == existing_bytes

    # Every created or completed page has frontmatter and passes page-meta schema!
    for rel in (
        "raw/zh-doc.md",
        "wiki/heading-only.md",
        "wiki/en-note.md",
        "wiki/INDEX.md",
        "wiki/LOG.md",
    ):
        text = (target_root / rel).read_text(encoding="utf-8")
        assert text.startswith("---\n"), rel
        fm, _body = parse_document(text, strict=True)
        assert validate_frontmatter(fm) == [], (rel, fm, validate_frontmatter(fm))

    # Specific metadata assertions
    raw_fm, _ = parse_document((target_root / "raw" / "zh-doc.md").read_text(encoding="utf-8"), strict=True)
    assert raw_fm["type"] == "raw_source"
    assert raw_fm["role"] == "raw_source"
    assert raw_fm["layer"] == "source"
    assert raw_fm["lang"] == "zh"
    assert len(raw_fm["summary"].replace("\n", "")) == 160
    assert raw_fm["summary"].startswith("这是一段关于知识库")

    en_fm, _ = parse_document((target_root / "wiki" / "en-note.md").read_text(encoding="utf-8"), strict=True)
    assert en_fm["type"] == "note"
    assert en_fm["role"] == "note"
    assert en_fm["layer"] == "wiki"
    assert en_fm["lang"] == "en"
    assert en_fm["summary"].strip() == "First English prose line here."

    ho_fm, _ = parse_document((target_root / "wiki" / "heading-only.md").read_text(encoding="utf-8"), strict=True)
    assert ho_fm["summary"].strip() == "heading-only"

    idx_fm, _ = parse_document((target_root / "wiki" / "INDEX.md").read_text(encoding="utf-8"), strict=True)
    assert idx_fm["summary"].strip() == "INDEX"


def test_m1_cli_normalize_vault_lang_override(tmp_path, capsys):
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / "wiki" / "en.md").write_text("# English\n\nPlain English prose.\n", encoding="utf-8")

    rc = cli.main(["normalize-vault", str(vault), "--apply", "--in-place", "--lang", "zh"])
    assert rc == 0, capsys.readouterr()
    fm, _ = parse_document((vault / "wiki" / "en.md").read_text(encoding="utf-8"), strict=True)
    assert fm["lang"] == "zh"
    idx_fm, _ = parse_document((vault / "wiki" / "INDEX.md").read_text(encoding="utf-8"), strict=True)
    assert idx_fm["lang"] == "zh"

    # Invalid short --lang exits 2
    rc_bad = cli.main(["normalize-vault", str(vault), "--apply", "--lang", "z"])
    assert rc_bad == 2
