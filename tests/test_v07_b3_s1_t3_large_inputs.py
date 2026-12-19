"""v0.7 batch 3 S1 (T3) tests: 128 KiB large-input warning, cached silence, budget parity, docs."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from octopus_kb_compound import controls, propose
from tests.test_phase1c_controls import _ACCOUNTING, _install_transport, _vault
from tests.test_phase2a_lineage import _allow_default_endpoint

REPO_ROOT = Path(__file__).resolve().parents[1]
SERVED = "qwen2.5:7b-instruct"
LIMIT = 128 * 1024  # 131072 bytes


def _wrap_ops(entry: str = "2026-12-19: large") -> bytes:
    payload = {
        "operations": [
            {
                "op": "append_log",
                "path": "wiki/LOG.md",
                "entry": entry,
                "rationale": "r",
                "confidence": 1.0,
            }
        ]
    }
    return json.dumps(
        {"choices": [{"message": {"content": json.dumps(payload)}}], "model": SERVED, "usage": {}}
    ).encode("utf-8")


def test_exactly_128_kib_sends_without_warning(tmp_path, monkeypatch, capsys):
    vault, raw = _vault(tmp_path)
    raw.write_bytes(b"a" * LIMIT)
    assert len(raw.read_bytes()) == LIMIT

    calls = _install_transport(monkeypatch, [_wrap_ops()])
    _allow_default_endpoint(monkeypatch)
    res = propose.propose_from_raw(raw, vault)
    assert res.replayed is False
    assert len(calls) == 1
    assert capsys.readouterr().err == ""


def test_exactly_128_kib_multibyte_utf8_sends_without_warning(tmp_path, monkeypatch, capsys):
    vault, raw = _vault(tmp_path)
    # '汉' is 3 UTF-8 bytes; 43690 * 3 = 131070 + 2 ASCII bytes = 131072 UTF-8 bytes.
    text = ("汉" * (LIMIT // 3)) + ("a" * (LIMIT % 3))
    assert len(text.encode("utf-8")) == LIMIT
    raw.write_text(text, encoding="utf-8")

    calls = _install_transport(monkeypatch, [_wrap_ops()])
    _allow_default_endpoint(monkeypatch)
    propose.propose_from_raw(raw, vault)
    assert len(calls) == 1
    assert capsys.readouterr().err == ""


def test_one_byte_over_128_kib_sends_with_one_warning_and_cached_replay_prints_none(
    tmp_path, monkeypatch, capsys
):
    vault, raw = _vault(tmp_path)
    raw.write_bytes(b"a" * (LIMIT + 1))

    calls = _install_transport(monkeypatch, [_wrap_ops()])
    _allow_default_endpoint(monkeypatch)
    first = propose.propose_from_raw(raw, vault)
    assert first.replayed is False
    assert len(calls) == 1

    err = capsys.readouterr().err
    lines = [line for line in err.splitlines() if line.strip()]
    assert len(lines) == 1
    assert "raw/demo.md" in lines[0]
    assert str(LIMIT + 1) in lines[0]
    assert "context" in lines[0].lower() or "ignore" in lines[0].lower()

    # Cached replay: 0 calls and 0 warnings!
    second = propose.propose_from_raw(raw, vault)
    assert second.replayed is True
    assert len(calls) == 1
    assert capsys.readouterr().err == ""


def test_large_input_retry_prints_only_one_warning(tmp_path, monkeypatch, capsys):
    vault, raw = _vault(tmp_path)
    raw.write_bytes(b"b" * (LIMIT + 10))

    calls = _install_transport(monkeypatch, [b"not-json", _wrap_ops()])
    _allow_default_endpoint(monkeypatch)
    propose.propose_from_raw(raw, vault)
    assert len(calls) == 2

    lines = [line for line in capsys.readouterr().err.splitlines() if line.strip()]
    assert len(lines) == 1


def test_budget_input_tokens_still_defers_with_oversized_prompt_and_no_large_warning(
    tmp_path, monkeypatch, capsys
):
    vault, raw = _vault(tmp_path)
    raw.write_bytes(b"c" * (LIMIT + 50))
    calls = _install_transport(monkeypatch, [_wrap_ops()])
    monkeypatch.setenv(
        "OCTOPUS_KB_MODEL_POLICY",
        json.dumps(
            {
                "endpoints": [
                    {
                        "name": "default",
                        "base_url": "http://localhost:11434/v1",
                        "model": SERVED,
                        "accounting": _ACCOUNTING,
                    }
                ],
                "budget": {
                    "family": "kb.propose",
                    "calls": 8,
                    "input_tokens": 5000,
                    "output_tokens": 8000,
                    "images": 0,
                    "gpu_seconds": 0,
                },
            }
        ),
    )

    with pytest.raises(propose.ProposeDeferred) as caught:
        propose.propose_from_raw(raw, vault)
    assert caught.value.reason == "oversized_prompt"
    assert calls == []
    assert capsys.readouterr().err == ""


def test_readme_and_changelog_document_s1_catalog_warning_and_pass_redaction_scan():
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert controls.scan_text(readme, "enforce") == (readme, 0)
    assert controls.scan_text(changelog, "enforce") == (changelog, 0)

    # T2 catalog disclosure, opt-out, and replay-key cost in README
    assert "max_catalog_bytes" in readme
    assert "0" in readme
    low_readme = readme.lower()
    assert "confidential" in low_readme
    assert "replay" in low_readme
    # T3 128 KiB warning documented alongside budget.input_tokens / oversized_prompt
    assert "128 KiB" in readme
    assert "input_tokens" in readme
    assert "oversized_prompt" in readme
