"""Tier B round 2 regression tests for R-A (span-based redaction) and R-B (known-secret scrub)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from octopus_kb_compound import controls, llm
from octopus_kb_compound.propose import propose_from_raw
from tests.test_phase1c_controls import _ACCOUNTING, _install_transport, _proposal, _vault


REMOTE = "https://remote.example.invalid/v1"
LOOPBACK = "http://127.0.0.1:11434/v1"
MODEL = "qwen2.5:7b-instruct"
POLICY_ENV = "OCTOPUS_KB_MODEL_POLICY"
SYNTH_KEY = "sk-proj-SYNTHETICKey123456789_"
SYNTH_URL = "https://u:PWCanary@host.invalid/v1?key=QueryCanary"


def _configure(vault: Path, monkeypatch, endpoint: str = REMOTE, *, api_key: str = "synthetic-env-canary") -> Path:
    meta = vault / ".octopus-kb"
    meta.mkdir(exist_ok=True)
    (meta / "config.toml").write_text(
        'version = 1\n[llm]\ndefault_profile = "test"\n'
        '[llm.profiles.test]\napi_key_env = "TEST_R2_AB_KEY"\n'
        f"base_url = {json.dumps(endpoint)}\n"
        f'model = "{MODEL}"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("TEST_R2_AB_KEY", api_key)
    monkeypatch.setenv(
        POLICY_ENV,
        json.dumps({"endpoints": [{"base_url": endpoint, "model": MODEL, "accounting": _ACCOUNTING}]}),
    )
    return meta


# --- R-A: Span-based redaction at transport level ---


@pytest.mark.parametrize("endpoint", [LOOPBACK, REMOTE])
@pytest.mark.parametrize(
    "case,source,forbidden_fragments",
    [
        ("heading_then_bearer", "## Token\nBearer fullAuthCanary0123", ["fullAuthCanary0123"]),
        (
            "embedded_prefixed_in_scheme",
            "Authorization: Bearer sk-01234567.plus/SuffixCanary==",
            ["sk-01234567", "SuffixCanary", ".plus/SuffixCanary=="],
        ),
        (
            "standalone_embedded_prefixed_in_scheme",
            "Bearer sk-01234567.plus/SuffixCanary==",
            ["sk-01234567", "SuffixCanary", ".plus/SuffixCanary=="],
        ),
        ("emphasis_key", f"_{SYNTH_KEY}_", [SYNTH_KEY, "SYNTHETICKey123456789"]),
        ("wrapped_newline_key", "sk-01234567\n89abcdef", ["sk-01234567", "89abcdef"]),
        ("wrapped_blockquote_key", "> sk-01234567\n> 89abcdef", ["sk-01234567", "89abcdef"]),
        ("wrapped_backslash_key", "sk-01234567\\\n89abcdef", ["sk-01234567", "89abcdef"]),
        ("header_punct_alphabet", "Authorization: Bearer ____----____----", ["____----____----"]),
        ("header_short_value", "Authorization: Bearer xyz", ["Bearer xyz"]),
        ("proxy_header_short", "Proxy-Authorization: Basic abc", ["Basic abc"]),
        ("header_folded_basic", "Authorization: bAsIc\nYTo=", ["YTo="]),
        ("json_escaped_newline", json.dumps({"Authorization": "Bearer\nFullCanary012345"}), ["FullCanary012345"]),
        ("yaml_quoted_scheme", 'auth: Bearer "quotedCanary0123"', ["quotedCanary0123"]),
        ("credential_url_in_note", SYNTH_URL, ["PWCanary", "QueryCanary"]),
        ("api_key_header", "X-API-Key: OtherCanary0123", ["OtherCanary0123"]),
    ],
)
def test_ra_transport_masks_every_secret_fragment_both_endpoints(
    tmp_path, monkeypatch, endpoint, case, source, forbidden_fragments
):
    vault, raw = _vault(tmp_path)
    _configure(vault, monkeypatch, endpoint=endpoint)
    raw.write_text(source + "\n", encoding="utf-8")
    calls = _install_transport(monkeypatch, [_proposal(f"ra-{case}")])
    if case in {"wrapped_newline_key", "wrapped_blockquote_key", "wrapped_backslash_key", "header_folded_basic"}:
        from octopus_kb_compound.propose import ProposeDeferred

        with pytest.raises(ProposeDeferred) as caught:
            propose_from_raw(raw, vault)
        assert caught.value.reason == "redaction_changes_lines"
        assert calls == []
        deferred_text = (vault / caught.value.path).read_text(encoding="utf-8")
        decision = controls.load_policy().apply(endpoint=endpoint, model=MODEL, texts=[source + "\n"])
        assert decision.allowed
        redacted = decision.texts[0]
        for frag in forbidden_fragments:
            assert frag not in deferred_text
            assert frag not in redacted, f"[{case}] fragment {frag!r} leaked on {endpoint}"
        assert "[REDACTED_SECRET]" in redacted
        return
    propose_from_raw(raw, vault)
    assert len(calls) == 1
    outbound = calls[0]["messages"][0]["content"]
    for frag in forbidden_fragments:
        assert frag not in outbound, f"[{case}] fragment {frag!r} leaked on {endpoint}"
    assert "[REDACTED_SECRET]" in outbound


def test_ra_heading_preserved_and_scheme_masked_whole_single_span():
    text = "## Token\nBearer fullAuthCanary0123"
    redacted, hits = controls.scan_text(text, "enforce")
    assert redacted == "## Token\n[REDACTED_SECRET]"
    assert hits == 1

    embedded = "Bearer sk-01234567.plus/SuffixCanary=="
    redacted_emb, hits_emb = controls.scan_text(embedded, "enforce")
    assert redacted_emb == "[REDACTED_SECRET]"
    assert hits_emb == 1

    # Pinned policy.json compatibility
    assert controls.scan_text("token sk-abcdefghijklmnopqrstuvwxyz", "enforce") == (
        "token [REDACTED_SECRET]",
        1,
    )


def test_ra_prose_corpus_english_and_chinese_passes_byte_identical():
    prose = (
        "## Basic setup\n"
        "## Token\n"
        "Token count = 7\n"
        "Basic authentication is optional.\n"
        "Basic authentication.\n"
        "class Token extends Node {}\n"
        "Bearer bonds are negotiable.\n"
        "发布说明：版本 v0.6.1（内部构建 10.5.141.222）于 2026-12-15 10:30:00 发布，"
        "ISO 时间戳 2026-12-15T12:31:00.123+08:00，对比区间 2026-04-18 - 2026-12-31。\n"
        "普通链接 https://docs.example.com/guide?page=2&lang=zh 与普通编码 dGVzdF9ibG9i 保持原样。\n"
    )
    redacted, hits = controls.scan_text(prose, "enforce")
    assert redacted == prose
    assert hits == 0


def test_ra_dead_private_wrappers_deleted():
    for name in ("_count_secret_hits", "_count_pii_hits", "_count_hits", "_redact_pii", "_redact_secrets"):
        assert not hasattr(controls, name), f"dead wrapper {name} should be removed"


# --- R-B: Known-secret scrub ---


def test_rb_scrub_removes_active_process_secrets_and_ra_spans():
    opaque = "opaque-runtime-api-key-no-prefix"
    with controls.secret_scope((opaque, "Bearer header-opaque-token")):
        out = controls.scrub(
            f"Upstream rejected {opaque} and header-opaque-token and {SYNTH_KEY}"
        )
    assert opaque not in out
    assert "header-opaque-token" not in out
    assert SYNTH_KEY not in out
    assert out.count("[REDACTED_SECRET]") == 3

    # Scope exits cleanly without leaking global state
    assert controls.scrub(f"plain {opaque}") == f"plain {opaque}"


def test_rb_chat_client_scrubs_echoed_opaque_api_key_in_error():
    opaque = "opaque-key-without-standard-prefix"
    client = llm.ChatClient(
        REMOTE,
        api_key=opaque,
        default_model=MODEL,
        max_retries=0,
        transport=lambda method, url, headers, body, timeout: (
            503,
            {"error": {"message": f"Invalid API key: {headers['Authorization'].split()[1]}"}},
        ),
    )
    with pytest.raises(llm.LLMNetworkError) as err:
        client.chat(llm.ChatRequest(messages=[{"role": "user", "content": "hi"}]))
    assert opaque not in str(err.value)
    assert "[REDACTED_SECRET]" in str(err.value)
