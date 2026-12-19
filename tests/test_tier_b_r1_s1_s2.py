"""Tier B round 1 regression tests for S1 (secret masking) and S2 (remote PII & mode validation)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from octopus_kb_compound import cli
from octopus_kb_compound.controls import Policy, PolicyError, load_policy, scan_text
from octopus_kb_compound.propose import ProposeInputError, propose_from_raw
from tests.test_phase1c_controls import _ACCOUNTING, _install_transport, _proposal, _vault


REMOTE = "https://remote.example.invalid/v1"
LOOPBACK = "http://127.0.0.1:11434/v1"
MODEL = "qwen2.5:7b-instruct"
POLICY_ENV = "OCTOPUS_KB_MODEL_POLICY"


def _configure(vault: Path, monkeypatch, endpoint: str = REMOTE, mode=None) -> Path:
    meta = vault / ".octopus-kb"
    meta.mkdir(exist_ok=True)
    (meta / "config.toml").write_text(
        'version = 1\n[llm]\ndefault_profile = "test"\n'
        '[llm.profiles.test]\napi_key_env = "TEST_S12_KEY"\n'
        f"base_url = {json.dumps(endpoint)}\n"
        f'model = "{MODEL}"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("TEST_S12_KEY", "synthetic-env-key")
    ep: dict = {"base_url": endpoint, "model": MODEL, "accounting": _ACCOUNTING}
    if mode is not None:
        ep["text_f4"] = mode
    monkeypatch.setenv(POLICY_ENV, json.dumps({"endpoints": [ep]}))
    return meta


# --- S1: Outbound secret masking at the transport level ---


@pytest.mark.parametrize("endpoint", [REMOTE, LOOPBACK])
def test_s1_transport_masks_all_secret_variants_local_and_remote(tmp_path, monkeypatch, endpoint):
    vault, raw = _vault(tmp_path)
    _configure(vault, monkeypatch, endpoint=endpoint)

    previously_detected = [
        "sk-proj-0123456789_ab-cdefghijk",
        "sk-ant-api03-a_B-cDeFgHiJ0123456789",
        "sk-1234567890123456789",
        "ghp_" + "a" * 36,
        "github_pat_" + "a" * 22 + "_" + "b" * 59,
        "AKIA" + "A" * 16,
        "Bearer ABCDEFGHIJKL_01",
        "-----BEGIN PRIVATE KEY-----\nSYNTHETIC_KEY\n-----END PRIVATE KEY-----",
    ]
    # Same-line credential-like auth schemes, Authorization headers, and wrapped prefixed keys
    survivors = [
        "bearer abcDEFGH0123",
        "BEARER TOKEN_TEST_1234567",
        "Bearer abcd~xyz123456",
        "Authorization: Bearer short",
        "Authorization: bAsIc\nYTo=",
        "Basic dXNlcjpwYXNz==",
        "Token abc_def-123.456~7+8/9==",
        "token\tSECRET_VAL_99",
        "sk-proj-0123456789_abcdefgh-",
        "sk-ant-0123456789_abcdefgh_",
        "sk-01234567\n89abcdef",
        "SK-PROJ-0123456789_ab-cdefghijk",
        "SK-ANT-api03-0123456789_ab",
    ]
    canary_fragments = [
        "abcDEFGH0123",
        "TOKEN_TEST_1234567",
        "abcd~xyz123456",
        "Bearer short",
        "dXNlcjpwYXNz==",
        "YTo=",
        "abc_def-123.456~7+8/9==",
        "SECRET_VAL_99",
        "sk-proj-0123456789_abcdefgh-",
        "sk-ant-0123456789_abcdefgh_",
        "sk-01234567",
        "89abcdef",
        "SK-PROJ-0123456789_ab-cdefghijk",
        "SK-ANT-api03-0123456789_ab",
        "SYNTHETIC_KEY",
    ]

    raw.write_text(
        json.dumps({"quoted": previously_detected[:-1]})
        + "\n"
        + previously_detected[-1]
        + "\n"
        + "\n".join(survivors)
        + "\n",
        encoding="utf-8",
    )
    from octopus_kb_compound.controls import load_policy
    from octopus_kb_compound.propose import ProposeDeferred

    calls = _install_transport(monkeypatch, [_proposal("s1-ok")])
    with pytest.raises(ProposeDeferred) as caught:
        propose_from_raw(raw, vault)
    assert caught.value.reason == "redaction_changes_lines"
    assert calls == []
    deferred_text = (vault / caught.value.path).read_text(encoding="utf-8")
    for fragment in canary_fragments:
        assert fragment not in deferred_text

    # Policy still masks every multi-line and single-line variant without leaking any canary.
    decision = load_policy().apply(endpoint=endpoint, model=MODEL, texts=[raw.read_text(encoding="utf-8")])
    assert decision.allowed
    redacted_all = decision.texts[0]
    for item in previously_detected + survivors:
        assert item not in redacted_all, f"secret survived redaction on {endpoint}: {item!r}"
    for fragment in canary_fragments:
        assert fragment not in redacted_all, f"secret fragment survived redaction on {endpoint}: {fragment!r}"
    assert "[REDACTED_SECRET]" in redacted_all
    assert "[REDACTED_PHONE]" not in redacted_all

    # Single-line variants still pass the line-preservation guard and reach transport masked.
    single_prev = [item for item in previously_detected if "\n" not in item]
    single_surv = [item for item in survivors if "\n" not in item]
    single_raw = vault / "raw" / "demo-single-line.md"
    single_raw.write_text(
        json.dumps({"quoted": single_prev}) + "\n" + "\n".join(single_surv) + "\n",
        encoding="utf-8",
    )
    single_calls = _install_transport(monkeypatch, [_proposal("s1-ok-single")])
    propose_from_raw(single_raw, vault)
    assert len(single_calls) == 1
    outbound = single_calls[0]["messages"][0]["content"]
    for item in single_prev + single_surv:
        assert item not in outbound, f"secret survived outbound on {endpoint}: {item!r}"
    for fragment in canary_fragments:
        assert fragment not in outbound, f"secret fragment survived outbound on {endpoint}: {fragment!r}"
    assert "[REDACTED_SECRET]" in outbound
    assert "[REDACTED_PHONE]" not in outbound


def test_s1_bearer_newline_and_auth_schemes_use_secret_redactor_not_phone():
    for sample in [
        "Bearer 123456789012",
        "bearer abcDEFGH0123",
        "Basic\tdXNlcjpwYXNz==",
        "Token 1234567890==",
        "sk-123456789012",
    ]:
        for mode in ("observe", "enforce"):
            redacted, hits = scan_text(sample, mode)
            assert redacted == "[REDACTED_SECRET]", (sample, mode, redacted)
            assert "[REDACTED_PHONE]" not in redacted
            assert hits == 1


def test_s1_policy_fixture_token_prefix_with_sk_key_stays_compatible():
    redacted, hits = scan_text("token sk-abcdefghijklmnopqrstuvwxyz", "enforce")
    assert redacted == "token [REDACTED_SECRET]"
    assert hits == 1


# --- S2: Redaction mode enum validation ---


@pytest.mark.parametrize("bad_mode", ["ENFORCE", "Observe", "enfroce", "", True, False, 1, 0])
def test_s2_invalid_text_f4_mode_fails_closed_before_send(tmp_path, monkeypatch, capsys, bad_mode):
    vault, raw = _vault(tmp_path)
    _configure(vault, monkeypatch, endpoint=REMOTE, mode=bad_mode)
    raw.write_text("contact person@example.org\n", encoding="utf-8")
    calls = _install_transport(monkeypatch, [_proposal("never")])

    with pytest.raises(PolicyError, match="text_f4"):
        load_policy()
    with pytest.raises(PolicyError, match="text_f4"):
        Policy({"endpoints": [{"base_url": REMOTE, "model": MODEL, "text_f4": bad_mode, "accounting": _ACCOUNTING}]})
    with pytest.raises(ProposeInputError, match="text_f4"):
        propose_from_raw(raw, vault)
    assert calls == []

    rc = cli.main(["propose", str(raw), "--vault", str(vault)])
    assert rc == 2
    assert "text_f4" in capsys.readouterr().err
    assert calls == []


@pytest.mark.parametrize("bad_mode", ["ENFORCE", "enfroce", "", True, 1])
def test_s2_scan_text_rejects_invalid_mode(bad_mode):
    with pytest.raises(PolicyError, match="text_f4"):
        scan_text("contact person@example.org", bad_mode)


# --- S2: Remote PII masking (dates/times, CJK boundaries, plain 10+ digits) ---


def test_s2_remote_pii_masked_at_transport_preserving_dates_and_times(tmp_path, monkeypatch):
    vault, raw = _vault(tmp_path)
    _configure(vault, monkeypatch, endpoint=REMOTE)

    lines = [
        "person@example.org",
        "13800138000",
        "415-555-0199",
        "请致电13800138000谢谢",
        "请联系person@example.org查询",
        "请联系zhang@example.com或13800138000谢谢",
        "2026-12-14 415-555-0199",
        "2026-12-15 138-0013-8000",
        "415-555-0199 12:30",
        "10:30 415-555-0199",
        "10:30 (555) 123-4567",
        "4155550199",
    ]
    raw.write_text("\n".join(lines) + "\n", encoding="utf-8")
    calls = _install_transport(monkeypatch, [_proposal("s2-ok")])
    propose_from_raw(raw, vault)
    outbound = calls[0]["messages"][0]["content"]

    for canary in [
        "person@example.org",
        "zhang@example.com",
        "13800138000",
        "415-555-0199",
        "138-0013-8000",
        "(555) 123-4567",
        "4155550199",
    ]:
        assert canary not in outbound, f"PII leaked on remote transport: {canary!r}"

    # Dates and times themselves stay readable alongside masked phones
    assert "2026-12-14 [REDACTED_PHONE]" in outbound
    assert "2026-12-15 [REDACTED_PHONE]" in outbound
    assert "[REDACTED_PHONE] 12:30" in outbound
    assert "10:30 [REDACTED_PHONE]" in outbound
    assert "请联系[REDACTED_EMAIL]或[REDACTED_PHONE]谢谢" in outbound
    assert "请致电[REDACTED_PHONE]谢谢" in outbound
    assert "请联系[REDACTED_EMAIL]查询" in outbound


def test_s2_date_and_time_controls_not_overmasked():
    safe_samples = [
        "2026-12-15 12:31:00",
        "2026-12-15T12:31:00.123+08:00",
        "12:32 12:33",
        "v0.6.1",
        "2026-12-15\n2026-12-16",
        "版本 10.5.141.222：测试",
        "12345\n67890",
    ]
    for sample in safe_samples:
        redacted, hits = scan_text(sample, "enforce")
        assert (redacted, hits) == (sample, 0), (sample, redacted, hits)
