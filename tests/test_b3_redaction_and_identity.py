"""B3 regression tests: redaction, secret patterns, D5 loopback/remote PII, M4 raw-SHA identity (R7.1, R7.2, M4, D5, F10)."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from octopus_kb_compound.controls import Policy, RunBudget, load_policy, scan_text
from octopus_kb_compound.propose import propose_from_raw
from tests.test_phase1c_controls import _ACCOUNTING, _install_transport, _proposal, _vault, _wide_budget


REPO_ROOT = Path(__file__).resolve().parents[1]


# --- R7.1: _GENERIC_PHONE_RE never crosses newlines or matches dates/timestamps/times ---


@pytest.mark.parametrize(
    "text",
    [
        "Changelog:\n2026-04-18\n2026-04-19\nUpdated: 2026-12-14 14:30\nRange: 2026-01-01 - 2026-12-31",
        "ISO UTC: 2026-12-14T14:30:00Z and offset 2026-12-14T14:30:00+08:00",
        "Timestamp with seconds: 2026-12-14 14:30:00",
        "Two dates on one line: 2026-04-18 2026-04-19",
        "Hyphenated dates: 2026-04-18-2026-04-19",
        "Times: 09:00 - 10:30 and 14:45",
        "Line break between digits:\n12345\n67890\n",
    ],
)
def test_r7_1_dates_timestamps_times_and_newlines_not_masked_as_phone(text):
    redacted, hits = scan_text(text, "enforce")
    assert redacted == text
    assert hits == 0
    assert "[REDACTED_PHONE]" not in redacted


@pytest.mark.parametrize(
    "text,expected_fragment",
    [
        ("Call 555-123-4567 today", "[REDACTED_PHONE]"),
        ("Office 010-1234-5678", "[REDACTED_PHONE]"),
        ("Mobile 138-0013-8000", "[REDACTED_PHONE]"),
        ("Support 415 555 0199 at 14:30", "[REDACTED_PHONE] at 14:30"),
    ],
)
def test_r7_1_real_formatted_phones_still_masked_in_enforce_mode(text, expected_fragment):
    redacted, hits = scan_text(text, "enforce")
    assert expected_fragment in redacted
    assert hits >= 1


# --- F10: Secret patterns always enforced (both observe and enforce) ---


@pytest.mark.parametrize(
    "label,secret",
    [
        (
            "rsa_private_key",
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEAtestbody\n-----END RSA PRIVATE KEY-----",
        ),
        (
            "generic_private_key",
            "-----BEGIN PRIVATE KEY-----\nMC4CAQAwBQYDK2VwBCIEINtest\n-----END PRIVATE KEY-----",
        ),
        (
            "openssh_private_key",
            "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAABG5vbmU=\n-----END OPENSSH PRIVATE KEY-----",
        ),
        ("bearer_token", "Bearer eyJhbGciOiJIUzI1NiJ9.payload_part-123456"),
        ("sk_plain", "sk-abcdefghijklmnopqrstuvwxyz"),
        ("sk_with_dash_underscore", "sk-abc_def-1234567890ABCDEF"),
        ("sk_proj", "sk-proj-abc_def-1234567890ABCDEF"),
        ("sk_ant", "sk-ant-api03-abc_def-1234567890ABCDEF"),
        ("ghp", "ghp_1234567890abcdefABCDEF1234567890ab"),
        ("github_pat", "github_pat_11ABCDEFG_0123456789abcdefABCDEF"),
        ("aws_akia", "AKIAIOSFODNN7EXAMPLE"),
    ],
)
@pytest.mark.parametrize("mode", ["enforce", "observe"])
def test_f10_secret_patterns_always_enforced(label, secret, mode):
    text = f"prefix {secret} suffix"
    redacted, hits = scan_text(text, mode)
    assert secret not in redacted, (label, mode, redacted)
    assert redacted == "prefix [REDACTED_SECRET] suffix", (label, mode, redacted)
    assert hits >= 1


# --- D5: PII observe on loopback, enforce on remote; secrets always enforced ---


def test_d5_default_loopback_policy_observes_pii_and_enforces_secrets(monkeypatch, caplog):
    monkeypatch.delenv("OCTOPUS_KB_MODEL_POLICY", raising=False)
    policy = load_policy()
    sample = "email alice@example.com phone 555-123-4567 key sk-proj-abc_def-1234567890"
    with caplog.at_level(logging.INFO, logger="octopus_kb_compound.controls"):
        decision = policy.apply(
            endpoint="http://localhost:11434/v1",
            model="qwen2.5:7b-instruct",
            texts=[sample],
        )
    assert decision.allowed
    out = decision.texts[0]
    assert "alice@example.com" in out
    assert "555-123-4567" in out
    assert "sk-proj-abc_def-1234567890" not in out
    assert "[REDACTED_SECRET]" in out
    assert decision.hits >= 3
    # Observe mode logs PII hits without leaking raw PII
    assert any("observe" in rec.message for rec in caplog.records)
    assert all("alice@example.com" not in rec.message for rec in caplog.records)


@pytest.mark.parametrize(
    "endpoint,expect_pii_masked",
    [
        ("http://localhost:11434/v1", False),
        ("http://127.0.0.1:11434/v1", False),
        ("http://[::1]:11434/v1", False),
        ("https://api.openai.com/v1", True),
        ("https://api.deepseek.com/v1", True),
        ("http://192.168.1.50:11434/v1", True),
        ("http://localhost.evil.com/v1", True),
    ],
)
def test_d5_omitted_text_f4_defaults_by_loopback_vs_remote(endpoint, expect_pii_masked):
    policy = Policy(
        {
            "endpoints": [
                {
                    "name": "ep",
                    "base_url": endpoint,
                    "model": "test-model",
                    "accounting": _ACCOUNTING,
                }
            ]
        }
    )
    sample = "contact bob@example.com token ghp_1234567890abcdefABCDEF1234567890ab"
    decision = policy.apply(endpoint=endpoint, model="test-model", texts=[sample])
    assert decision.allowed
    out = decision.texts[0]
    assert "ghp_1234567890abcdefABCDEF1234567890ab" not in out
    assert "[REDACTED_SECRET]" in out
    if expect_pii_masked:
        assert "bob@example.com" not in out
        assert "[REDACTED_EMAIL]" in out
    else:
        assert "bob@example.com" in out


def test_d5_explicit_observe_on_remote_still_enforces_secrets():
    policy = Policy(
        {
            "endpoints": [
                {
                    "name": "remote-obs",
                    "base_url": "https://api.openai.com/v1",
                    "model": "gpt-4o-mini",
                    "text_f4": "observe",
                    "accounting": _ACCOUNTING,
                }
            ]
        }
    )
    sample = "mail carol@example.com aws AKIAIOSFODNN7EXAMPLE"
    decision = policy.apply(endpoint="https://api.openai.com/v1", model="gpt-4o-mini", texts=[sample])
    assert decision.allowed
    assert "carol@example.com" in decision.texts[0]
    assert "AKIAIOSFODNN7EXAMPLE" not in decision.texts[0]
    assert "[REDACTED_SECRET]" in decision.texts[0]


# --- M4: Proposal identity includes raw source SHA-256 ---


def test_m4_different_sources_redacting_to_same_text_get_distinct_proposal_ids(tmp_path, monkeypatch):
    monkeypatch.delenv("OCTOPUS_KB_CONFIG", raising=False)
    vault, raw = _vault(tmp_path)
    # Enforce mode on loopback explicitly so bank-card numbers redact to identical text
    monkeypatch.setenv(
        "OCTOPUS_KB_MODEL_POLICY",
        json.dumps(
            {
                "endpoints": [
                    {
                        "name": "strict-local",
                        "base_url": "http://localhost:11434/v1",
                        "model": "qwen2.5:7b-instruct",
                        "text_f4": "enforce",
                        "accounting": _ACCOUNTING,
                    }
                ],
                "budget": _wide_budget(),
            }
        ),
    )
    calls = _install_transport(monkeypatch, [_proposal("p-a"), _proposal("p-b")])

    raw.write_text("order 1234567890123\n", encoding="utf-8")
    first = propose_from_raw(raw, vault)

    raw.write_text("order 9876543210987\n", encoding="utf-8")
    second = propose_from_raw(raw, vault)

    assert first.proposal_id != second.proposal_id
    assert first.path != second.path
    assert len(calls) == 2
    assert "[REDACTED_CARD]" in calls[0]["messages"][0]["content"]
    assert "[REDACTED_CARD]" in calls[1]["messages"][0]["content"]

    # Re-proposing exact same bytes still replays with zero extra sends
    replay = propose_from_raw(raw, vault)
    assert replay.replayed is True
    assert replay.proposal_id == second.proposal_id
    assert len(calls) == 2


def test_m4_different_secrets_at_same_path_on_loopback_get_distinct_ids(tmp_path, monkeypatch):
    monkeypatch.delenv("OCTOPUS_KB_MODEL_POLICY", raising=False)
    monkeypatch.delenv("OCTOPUS_KB_CONFIG", raising=False)
    vault, raw = _vault(tmp_path)
    calls = _install_transport(monkeypatch, [_proposal("s-a"), _proposal("s-b")])

    raw.write_text("key sk-proj-aaa_1111111111111111\n", encoding="utf-8")
    first = propose_from_raw(raw, vault)

    raw.write_text("key sk-proj-bbb_2222222222222222\n", encoding="utf-8")
    second = propose_from_raw(raw, vault)

    assert first.proposal_id != second.proposal_id
    assert len(calls) == 2
    assert "sk-proj-aaa_1111111111111111" not in calls[0]["messages"][0]["content"]
    assert "sk-proj-bbb_2222222222222222" not in calls[1]["messages"][0]["content"]


# --- R7.2 & CHANGELOG documentation ---


def test_r7_2_run_budget_documented_as_per_request_bound():
    doc = (RunBudget.__doc__ or "").lower()
    assert "per-request" in doc or "single" in doc


def test_changelog_records_b3_policy_digest_and_proposal_id_change():
    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    unreleased = changelog.split("## [0.6.1]", 1)[1].split("## [0.6.0]", 1)[0]
    assert "proposal ID" in unreleased or "proposal id" in unreleased.lower()
    assert "append_log" in unreleased
