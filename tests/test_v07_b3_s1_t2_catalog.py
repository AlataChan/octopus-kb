"""v0.7 batch 3 S1 (T2) tests: redacted wiki page catalog, eligibility, ordering, byte cap, timing."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from octopus_kb_compound import cli, config, controls, propose
from tests.test_phase1c_controls import _ACCOUNTING, _install_transport, _vault
from tests.test_phase2a_lineage import (
    _activate_partial,
    _allow_default_endpoint,
    _seed_wiki,
    world,  # noqa: F401
)

SERVED = "qwen2.5:7b-instruct"
LOCAL_URL = "http://localhost:11434/v1"
REMOTE_URL = "https://remote.example.invalid/v1"


def _wrap_ops() -> bytes:
    payload = {
        "operations": [
            {
                "op": "append_log",
                "path": "wiki/LOG.md",
                "entry": "2026-12-19: catalog test",
                "rationale": "r",
                "confidence": 1.0,
            }
        ]
    }
    return json.dumps(
        {"choices": [{"message": {"content": json.dumps(payload)}}], "model": SERVED, "usage": {}}
    ).encode("utf-8")


def _write_wiki_page(
    vault: Path,
    rel: str,
    *,
    title: str,
    role: str = "concept",
    aliases: list[str] | None = None,
    summary: str | None = "Default summary.",
    body: str = "BODY_SECRET_NEVER_SENT\n",
) -> Path:
    target = vault / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "---",
        f"title: {json.dumps(title, ensure_ascii=False)}",
        f"type: {role if role in {'concept', 'entity', 'comparison', 'timeline', 'log', 'note', 'meta', 'raw_source'} else 'note'}",
        "lang: zh",
        f"role: {role}",
        "layer: wiki",
    ]
    if aliases is not None:
        lines.append(f"aliases: {json.dumps(aliases, ensure_ascii=False)}")
    if summary is not None:
        lines.append(f"summary: {json.dumps(summary, ensure_ascii=False)}")
    lines.extend(["---", "", body])
    target.write_text("\n".join(lines), encoding="utf-8")
    return target


def _extract_catalog_section(prompt: str) -> str:
    marker = "EXISTING WIKI CATALOG:\n"
    end_marker = "\n\nPAGE RULES:\n"
    assert marker in prompt, "prompt missing EXISTING WIKI CATALOG section"
    assert end_marker in prompt, "prompt missing PAGE RULES section"
    return prompt.split(marker, 1)[1].split(end_marker, 1)[0]


def _write_config(
    vault: Path,
    *,
    base_url: str = LOCAL_URL,
    api_key_env: str | None = None,
    propose_section: str = "",
) -> None:
    cfg = vault / ".octopus-kb" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "version = 1",
        "[llm]",
        'default_profile = "default"',
        "[llm.profiles.default]",
        f'base_url = "{base_url}"',
        f'model = "{SERVED}"',
    ]
    if api_key_env:
        lines.append(f'api_key_env = "{api_key_env}"')
    if propose_section:
        lines.append(propose_section)
    cfg.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _allow_endpoints(monkeypatch, *urls: str) -> None:
    monkeypatch.setenv(
        "OCTOPUS_KB_MODEL_POLICY",
        json.dumps(
            {
                "endpoints": [
                    {
                        "name": f"ep-{i}",
                        "base_url": url,
                        "model": SERVED,
                        "accounting": _ACCOUNTING,
                    }
                    for i, url in enumerate(urls)
                ],
                "budget": {
                    "family": "kb.propose",
                    "calls": 16,
                    "input_tokens": 50_000_000,
                    "output_tokens": 200_000,
                    "images": 8,
                    "gpu_seconds": 0,
                },
            }
        ),
    )


# --- Config validation ---


def test_propose_max_catalog_bytes_config_defaults_and_validation(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    assert config.load_config(vault).propose.max_catalog_bytes == 32 * 1024

    _write_config(vault, propose_section="[propose]\nmax_catalog_bytes = 0")
    assert config.load_config(vault).propose.max_catalog_bytes == 0

    _write_config(vault, propose_section="[propose]\nmax_catalog_bytes = 4096")
    assert config.load_config(vault).propose.max_catalog_bytes == 4096

    for bad_section in (
        "[propose]\nmax_catalog_bytes = -1",
        "[propose]\nmax_catalog_bytes = true",
        "[propose]\nmax_catalog_bytes = false",
        '[propose]\nmax_catalog_bytes = "1024"',
        "[propose]\nmax_catalog_bytes = 12.5",
    ):
        _write_config(vault, propose_section=bad_section)
        with pytest.raises(config.ConfigError):
            config.load_config(vault)

    # Top-level non-table `propose` is also refused.
    (vault / ".octopus-kb" / "config.toml").write_text(
        'version = 1\npropose = "not-a-table"\n',
        encoding="utf-8",
    )
    with pytest.raises(config.ConfigError):
        config.load_config(vault)


# --- Ordering, matching, fields, no body text ---


def test_catalog_orders_matching_cjk_and_ascii_boundary_pages_first_without_body(tmp_path, monkeypatch):
    vault, raw = _vault(tmp_path)
    # Remove default INDEX/LOG or keep them; add test pages.
    _write_wiki_page(
        vault,
        "wiki/concepts/aaa-unrelated.md",
        title="Alpha Unrelated",
        aliases=["A"],  # shorter than 2 chars -> ignored!
        summary="Unrelated summary alpha.",
        body="BODY_CANARY_ALPHA",
    )
    _write_wiki_page(
        vault,
        "wiki/concepts/zzz-kb.md",
        title="知识库",
        role="concept",
        aliases=["KBBase"],
        summary="核心知识库架构说明",
        body="BODY_CANARY_KB",
    )
    _write_wiki_page(
        vault,
        "wiki/concepts/mmm-rag.md",
        title="Retrieval",
        aliases=["RAG"],
        summary=None,  # missing summary -> empty string, never body text
        body="BODY_CANARY_RAG_NEVER_USED",
    )
    _write_wiki_page(
        vault,
        "wiki/concepts/bbb-dragon.md",
        title="Drag",
        aliases=["rag"],  # exact casefold alias
        summary="Wait test word boundary.",
        body="BODY_CANARY_DRAG",
    )
    _write_wiki_page(
        vault,
        "wiki/concepts/ccc-stem-trap.md",
        title="Unmatched Title",
        aliases=["OtherAlias"],
        summary="Filename stem must not match as alias.",
        body="BODY_CANARY_STEM",
    )
    # Mention "知识库" inside CJK compound, "A" (too short), "dragon" (must NOT match "rag" or "Drag"),
    # and "ccc-stem-trap" (filename stem must NOT match!).
    raw.write_text(
        "---\ntitle: \"2026Q4知识库架构方案V3\"\ntype: raw_source\nlang: zh\nrole: raw_source\n---\n"
        "讨论 2026Q4知识库架构方案V3 与 dragon 以及 A 和 ccc-stem-trap。\n",
        encoding="utf-8",
    )
    calls = _install_transport(monkeypatch, [_wrap_ops()])
    _allow_default_endpoint(monkeypatch)
    propose.propose_from_raw(raw, vault)

    assert len(calls) == 1
    outbound = calls[0]["messages"][0]["content"]
    catalog_text = _extract_catalog_section(outbound)
    rows = [json.loads(line) for line in catalog_text.splitlines()]

    # Only 知识库 matched -> MUST be listed FIRST even though path starts with zzz!
    assert rows[0]["path"] == "wiki/concepts/zzz-kb.md"
    assert rows[0]["title"] == "知识库"
    assert rows[0]["role"] == "concept"
    assert rows[0]["aliases"] == ["KBBase"]
    assert rows[0]["summary"] == "核心知识库架构说明"

    # Remaining non-matching pages are sorted strictly by path.
    rest_paths = [r["path"] for r in rows[1:]]
    assert rest_paths == sorted(rest_paths)

    # Missing summary is empty string; body text never appears anywhere in outgoing message.
    rag_row = next(r for r in rows if r["path"] == "wiki/concepts/mmm-rag.md")
    assert rag_row["summary"] == ""
    for canary in (
        "BODY_CANARY_ALPHA",
        "BODY_CANARY_KB",
        "BODY_CANARY_RAG_NEVER_USED",
        "BODY_CANARY_DRAG",
        "BODY_CANARY_STEM",
    ):
        assert canary not in outbound


def test_catalog_matches_existing_wikilink_and_ascii_word_boundaries(tmp_path, monkeypatch):
    vault, raw = _vault(tmp_path)
    _write_wiki_page(vault, "wiki/z-rag.md", title="RAG", summary="RAG page")
    _write_wiki_page(vault, "wiki/a-other.md", title="Other", summary="Other page")
    raw.write_text("See [[RAG]] in context.\n", encoding="utf-8")

    calls = _install_transport(monkeypatch, [_wrap_ops()])
    _allow_default_endpoint(monkeypatch)
    propose.propose_from_raw(raw, vault)

    rows = [json.loads(line) for line in _extract_catalog_section(calls[0]["messages"][0]["content"]).splitlines()]
    assert rows[0]["path"] == "wiki/z-rag.md"


# --- Eligibility: exclude_globs, symlinks, hard links, active revisions ---


def test_catalog_excludes_globs_symlinks_hardlinks_and_revision_parts(world, monkeypatch):  # noqa: F811
    vault, reviewer, _ = world
    _seed_wiki(vault)
    built, _res, rev_page = _activate_partial(vault, reviewer)

    (vault / ".octopus-kb.yml").write_text(
        'exclude_globs:\n  - "wiki/private/*"\n',
        encoding="utf-8",
    )
    _write_wiki_page(vault, "wiki/public.md", title="Public Page", summary="Visible summary.")
    excluded = _write_wiki_page(vault, "wiki/private/secret.md", title="EXCLUDED_TITLE", summary="EXCLUDED_SUMMARY")
    outside_dir = vault.parent / "outside_dir"
    outside_dir.mkdir()
    outside_page = outside_dir / "ext.md"
    outside_page.write_text("---\ntitle: OUTSIDE_LINK_TITLE\n---\n", encoding="utf-8")

    # 1. Symlink to excluded page
    (vault / "wiki" / "sym-to-excluded.md").symlink_to(excluded)
    # 2. Symlinked subdirectory inside wiki/
    (vault / "wiki" / "symdir").symlink_to(outside_dir)
    # 3. Hard link to managed revision file
    os.link(vault / rev_page, vault / "wiki" / "hardlinked-rev.md")
    # 4. Hard link to another regular file
    other = vault / "raw" / "other-hl.md"
    other.parent.mkdir(exist_ok=True)
    other.write_text("---\ntitle: HARDLINK_TITLE\nsummary: HARDLINK_SUM\n---\n", encoding="utf-8")
    os.link(other, vault / "wiki" / "hardlinked-raw.md")
    # 5. Hidden file under wiki/
    _write_wiki_page(vault, "wiki/.hidden.md", title="HIDDEN_TITLE", summary="HIDDEN_SUM")

    raw = vault / "raw" / "in.md"
    raw.write_text("Discuss Public Page.\n", encoding="utf-8")

    vaults_env = os.environ.get("OCTOPUS_KB_VAULTS")
    calls = _install_transport(monkeypatch, [_wrap_ops()])
    _allow_default_endpoint(monkeypatch)
    if vaults_env is not None:
        monkeypatch.setenv("OCTOPUS_KB_VAULTS", vaults_env)

    propose.propose_from_raw(raw, vault)
    outbound = calls[0]["messages"][0]["content"]
    catalog_text = _extract_catalog_section(outbound)
    rows = [json.loads(line) for line in catalog_text.splitlines()]
    paths = {r["path"] for r in rows}

    assert "wiki/public.md" in paths
    for forbidden_path in (
        "wiki/private/secret.md",
        "wiki/sym-to-excluded.md",
        "wiki/symdir/ext.md",
        "wiki/hardlinked-rev.md",
        "wiki/hardlinked-raw.md",
        "wiki/.hidden.md",
        rev_page,
    ):
        assert forbidden_path not in paths
    for forbidden_text in (
        "EXCLUDED_TITLE",
        "EXCLUDED_SUMMARY",
        "OUTSIDE_LINK_TITLE",
        "HARDLINK_TITLE",
        "HARDLINK_SUM",
        "HIDDEN_TITLE",
        "partial body",
    ):
        assert forbidden_text not in outbound


# --- Redaction inside secret_scope BEFORE 160-char clipping ---


def test_configured_secret_crossing_160_char_summary_cut_leaves_no_fragment(tmp_path, monkeypatch):
    vault, raw = _vault(tmp_path)
    opaque_secret = "q" * 24  # no recognisable prefix!
    _write_config(vault, base_url=REMOTE_URL, api_key_env="T2_OPAQUE_KEY")
    _write_wiki_page(
        vault,
        "wiki/concepts/secret-summary.md",
        title="Secret Summary Page",
        summary=("z" * 150) + opaque_secret + " trailing text",
    )

    calls = _install_transport(monkeypatch, [_wrap_ops()])
    monkeypatch.setenv("T2_OPAQUE_KEY", opaque_secret)
    _allow_endpoints(monkeypatch, REMOTE_URL)

    propose.propose_from_raw(raw, vault)
    outbound = calls[0]["messages"][0]["content"]
    assert "qqqqqqqq" not in outbound
    assert opaque_secret[:10] not in outbound
    catalog_text = _extract_catalog_section(outbound)
    row = next(
        json.loads(line)
        for line in catalog_text.splitlines()
        if json.loads(line)["path"] == "wiki/concepts/secret-summary.md"
    )
    assert len(row["summary"]) <= 160
    assert row["summary"].startswith("z" * 150)
    assert "qqqqqqqq" not in row["summary"]


def test_catalog_policy_denial_uses_normal_deferral_and_leaks_no_unredacted_value(tmp_path, monkeypatch):
    vault, raw = _vault(tmp_path)
    opaque_secret = "opaqueUnredactedCanary9988"
    _write_config(vault, base_url=REMOTE_URL, api_key_env="T2_DENY_KEY")
    _write_wiki_page(
        vault,
        "wiki/concepts/confidential.md",
        title="CONFIDENTIAL_TITLE_CANARY",
        summary=f"Summary with {opaque_secret}",
    )

    calls = _install_transport(monkeypatch, [_wrap_ops()])
    monkeypatch.setenv("T2_DENY_KEY", opaque_secret)
    monkeypatch.setenv("OCTOPUS_KB_MODEL_POLICY", json.dumps({"endpoints": []}))

    with pytest.raises(propose.ProposeDeferred) as caught:
        propose.propose_from_raw(raw, vault)
    assert caught.value.reason == "policy_denied"
    assert calls == []
    deferred_text = (vault / caught.value.path).read_text(encoding="utf-8")
    assert opaque_secret not in deferred_text
    assert "CONFIDENTIAL_TITLE_CANARY" not in deferred_text


# --- Byte cap, exact omitted count, skip-and-continue, cap smaller than omitted line, retry ---


def test_byte_cap_holds_after_redaction_skips_oversized_row_and_keeps_exact_omitted_count(tmp_path, monkeypatch):
    vault, raw = _vault(tmp_path)
    # Remove INDEX.md and LOG.md? Keep them or account for exact count.
    (vault / "wiki" / "INDEX.md").unlink()
    (vault / "wiki" / "LOG.md").unlink()
    # Row 1: very long summary (~250 bytes serialized) -> won't fit under cap=220
    _write_wiki_page(vault, "wiki/01-huge.md", title="HugeRow", summary="x" * 155)
    # Row 2: short row (~90 bytes serialized) -> fits!
    _write_wiki_page(vault, "wiki/02-small.md", title="SmallA", summary="ok")
    # Row 3: short row (~90 bytes serialized) -> fits!
    _write_wiki_page(vault, "wiki/03-small.md", title="SmallB", summary="ok")

    cap = 220
    _write_config(vault, base_url=LOCAL_URL, propose_section=f"[propose]\nmax_catalog_bytes = {cap}")
    # Also test retry (first response non-JSON, second valid) so retry message is checked too!
    calls = _install_transport(monkeypatch, [b"not-json", _wrap_ops()])
    _allow_default_endpoint(monkeypatch)

    propose.propose_from_raw(raw, vault)
    assert len(calls) == 2
    for call in calls:
        catalog_text = _extract_catalog_section(call["messages"][0]["content"])
        assert len(catalog_text.encode("utf-8")) <= cap
        lines = catalog_text.splitlines()
        assert lines[-1] == "1 pages omitted"
        included_paths = [json.loads(line)["path"] for line in lines[:-1]]
        assert included_paths == ["wiki/02-small.md", "wiki/03-small.md"]


def test_byte_cap_smaller_than_omitted_line_sends_empty_catalog_and_warns_stderr(tmp_path, monkeypatch, capsys):
    vault, raw = _vault(tmp_path)
    _write_wiki_page(vault, "wiki/one.md", title="One", summary="s")
    _write_config(vault, base_url=LOCAL_URL, propose_section="[propose]\nmax_catalog_bytes = 5")
    calls = _install_transport(monkeypatch, [_wrap_ops()])
    _allow_default_endpoint(monkeypatch)

    propose.propose_from_raw(raw, vault)
    catalog_text = _extract_catalog_section(calls[0]["messages"][0]["content"])
    assert catalog_text == ""
    err = capsys.readouterr().err
    assert "3" in err and "omitted" in err.lower()  # INDEX.md, LOG.md, one.md = 3 eligible pages


# --- Local and remote parity, cap=0 opt-out skips catalog work ---


def test_local_and_remote_receive_same_catalog_and_zero_disables_catalog(tmp_path, monkeypatch):
    vault, raw = _vault(tmp_path)
    _write_wiki_page(vault, "wiki/concepts/kb.md", title="知识库", aliases=["KB"], summary="知识库摘要")
    raw.write_text("关于知识库的笔记。\n", encoding="utf-8")

    # Local
    _write_config(vault, base_url=LOCAL_URL)
    local_calls = _install_transport(monkeypatch, [_wrap_ops()])
    _allow_endpoints(monkeypatch, LOCAL_URL, REMOTE_URL)
    propose.propose_from_raw(raw, vault)
    local_catalog = _extract_catalog_section(local_calls[0]["messages"][0]["content"])
    assert "知识库" in local_catalog

    # Remote
    _write_config(vault, base_url=REMOTE_URL)
    remote_calls = _install_transport(monkeypatch, [_wrap_ops()])
    _allow_endpoints(monkeypatch, LOCAL_URL, REMOTE_URL)
    propose.propose_from_raw(raw, vault)
    remote_catalog = _extract_catalog_section(remote_calls[0]["messages"][0]["content"])
    assert remote_catalog == local_catalog

    # Disabled (max_catalog_bytes = 0): skips catalog work completely and sends no wiki pages!
    _write_config(vault, base_url=LOCAL_URL, propose_section="[propose]\nmax_catalog_bytes = 0")
    zero_calls = _install_transport(monkeypatch, [_wrap_ops()])
    _allow_endpoints(monkeypatch, LOCAL_URL, REMOTE_URL)

    def fail_if_called(*args, **kwargs):
        raise AssertionError("catalog builder must not run when max_catalog_bytes == 0")

    monkeypatch.setattr(propose, "build_wiki_catalog", fail_if_called)
    propose.propose_from_raw(raw, vault)
    zero_catalog = _extract_catalog_section(zero_calls[0]["messages"][0]["content"])
    assert zero_catalog == ""
    assert "知识库摘要" not in zero_calls[0]["messages"][0]["content"]


def test_cli_exits_2_on_invalid_max_catalog_bytes(tmp_path, monkeypatch, capsys):
    vault, raw = _vault(tmp_path)
    _write_config(vault, propose_section="[propose]\nmax_catalog_bytes = -5")
    rc = cli.main(["propose", str(raw), "--vault", str(vault), "--json"])
    assert rc == 2
    assert "max_catalog_bytes" in capsys.readouterr().err


# --- 2,000-page catalog build performance (< 1s) ---


def test_2000_page_vault_builds_catalog_under_one_second(tmp_path, monkeypatch):
    from octopus_kb_compound.catalog import build_wiki_catalog

    vault = tmp_path / "big-vault"
    wiki = vault / "wiki" / "concepts"
    wiki.mkdir(parents=True)
    for i in range(2000):
        (wiki / f"page-{i:04d}.md").write_text(
            f"---\ntitle: \"Page {i:04d}\"\ntype: concept\nlang: en\nrole: concept\n"
            f"layer: wiki\naliases:\n  - Alias{i:04d}\nsummary: \"One-line summary for page {i:04d}.\"\n---\n\n"
            f"Body text for page {i:04d}.\n",
            encoding="utf-8",
        )
    _allow_default_endpoint(monkeypatch)
    policy = controls.load_policy()
    raw_body = "This document mentions Page 1999 and Alias0500.\n"

    with controls.secret_scope(()):
        t0 = time.perf_counter()
        result = build_wiki_catalog(
            vault,
            raw_body=raw_body,
            policy=policy,
            endpoint=LOCAL_URL,
            model=SERVED,
            max_catalog_bytes=32 * 1024,
        )
        elapsed = time.perf_counter() - t0

    assert result.allowed is True
    assert len(result.text.encode("utf-8")) <= 32 * 1024
    lines = result.text.splitlines()
    first_two = [json.loads(line)["path"] for line in lines[:2]]
    assert first_two == ["wiki/concepts/page-0500.md", "wiki/concepts/page-1999.md"]
    assert lines[-1].endswith("pages omitted")
    assert elapsed < 1.0, f"2,000-page catalog took {elapsed:.3f}s (limit 1.0s)"
