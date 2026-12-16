"""Tier B round 1 regression tests for S3 (no secrets in diagnostics) and F4 (policy lookup)."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from octopus_kb_compound import cli, controls, llm
from tests.test_phase1c_controls import _ACCOUNTING, _install_transport, _proposal, _vault


REMOTE = "https://remote.example.invalid/v1"
MODEL = "qwen2.5:7b-instruct"
POLICY_ENV = "OCTOPUS_KB_MODEL_POLICY"


def _write_external_config(tmp_path: Path, monkeypatch, endpoint: str, *, api_key: str = "synthetic-env-canary") -> Path:
    cfg = tmp_path / "external_config.toml"
    cfg.write_text(
        'version = 1\n[llm]\ndefault_profile = "test"\n'
        '[llm.profiles.test]\napi_key_env = "TEST_S3_KEY"\n'
        f"base_url = {json.dumps(endpoint)}\n"
        f'model = "{MODEL}"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("OCTOPUS_KB_CONFIG", str(cfg))
    monkeypatch.setenv("TEST_S3_KEY", api_key)
    return cfg


def _assert_no_canary_in_vault_or_stderr(vault: Path, stderr: str, canaries: list[str]) -> None:
    for canary in canaries:
        assert canary not in stderr, f"canary {canary!r} leaked to stderr: {stderr!r}"
    for path in vault.rglob("*"):
        if path.is_file():
            data = path.read_bytes().decode("utf-8", errors="replace")
            for canary in canaries:
                assert canary not in data, f"canary {canary!r} leaked in vault file {path.relative_to(vault)}"


# --- S3: sanitize_endpoint helper ---


@pytest.mark.parametrize(
    "raw_url,expected",
    [
        (
            "https://demo:synthetic-password@denied.invalid/v1?api_key=synthetic-query",
            "https://denied.invalid/v1?<redacted>",
        ),
        (
            "https://demo:synthetic-password@denied.invalid:8443/v1?a=1&b=2#access_token=secret",
            "https://denied.invalid:8443/v1?<redacted>",
        ),
        (
            "https://demo:synthetic-password@denied.invalid/v1",
            "https://denied.invalid/v1",
        ),
        (
            "http://user:pass@[::1]:11434/v1?token=abc",
            "http://[::1]:11434/v1?<redacted>",
        ),
        (
            "http://localhost:11434/v1",
            "http://localhost:11434/v1",
        ),
        (
            "https://api.openai.com/v1",
            "https://api.openai.com/v1",
        ),
    ],
)
def test_s3_sanitize_endpoint_strips_userinfo_and_redacts_query(raw_url, expected):
    assert controls.sanitize_endpoint(raw_url) == expected


# --- S3: test_denial_persists_url, test_mismatch_diagnostic, test_b4_echo, test_html_deferred + full vault grep ---


def test_s3_denial_sanitizes_url_in_stderr_and_deferred_record(tmp_path, monkeypatch, capsys):
    vault, raw = _vault(tmp_path)
    # Credentialed endpoints are rejected at load (R-D), before denial or transport
    cred_url = "https://demo:synthetic-password@denied.invalid/v1?api_key=synthetic-query"
    _write_external_config(tmp_path, monkeypatch, cred_url)
    monkeypatch.delenv(POLICY_ENV, raising=False)
    calls = _install_transport(monkeypatch, [])

    rc = cli.main(["propose", str(raw), "--vault", str(vault)])
    assert rc == 2
    assert calls == []
    stderr = capsys.readouterr().err
    assert "test" in stderr
    _assert_no_canary_in_vault_or_stderr(
        vault, stderr, ["synthetic-password", "synthetic-query", "synthetic-env-canary"]
    )

    # Non-credential query parameters still sanitize query on policy denial
    clean_url = "https://denied.invalid/v1?api-version=2024-02-01"
    _write_external_config(tmp_path, monkeypatch, clean_url)
    rc2 = cli.main(["propose", str(raw), "--vault", str(vault)])
    assert rc2 == 1
    stderr2 = capsys.readouterr().err
    deferred_files = list((vault / ".octopus-kb" / "deferred").glob("*.json"))
    assert len(deferred_files) == 1
    disk = deferred_files[0].read_text(encoding="utf-8")
    for output in (stderr2, disk):
        assert "https://denied.invalid/v1?<redacted>" in output
    _assert_no_canary_in_vault_or_stderr(vault, stderr2, ["2024-02-01", "synthetic-env-canary"])


def test_s3_mismatch_diagnostic_sanitizes_url_and_preserves_guidance(tmp_path, monkeypatch, capsys):
    vault, raw = _vault(tmp_path)
    url = "https://denied.invalid/v1?api-version=2024-02-01"
    _write_external_config(tmp_path, monkeypatch, url)
    monkeypatch.setenv(
        POLICY_ENV,
        json.dumps({"endpoints": [{"base_url": url, "model": MODEL, "accounting": _ACCOUNTING}]}),
    )
    body = json.loads(_proposal("unused"))
    body["model"] = "provider-v2"
    _install_transport(monkeypatch, [json.dumps(body)])

    rc = cli.main(["propose", str(raw), "--vault", str(vault)])
    assert rc == 1
    stderr = capsys.readouterr().err
    assert all(x in stderr for x in ["served_model_mismatch", "provider-v2", MODEL, "https://denied.invalid/v1?<redacted>"])
    _assert_no_canary_in_vault_or_stderr(vault, stderr, ["2024-02-01", "synthetic-env-canary"])


def test_s3_b4_echo_redacts_secrets_and_caps_body_without_headers():
    long_tail = "Z" * 300 + "TAIL_CANARY_BEYOND_200"
    client = llm.ChatClient(
        REMOTE,
        transport=lambda *args: (
            400,
            f"<html>invalid Authorization: Bearer SYNTHETIC_ABCDEF {long_tail}</html>",
        ),
    )
    with pytest.raises(llm.LLMError) as caught:
        client.chat(llm.ChatRequest(messages=[]))
    msg = str(caught.value)
    assert "400" in msg
    assert "SYNTHETIC_ABCDEF" not in msg
    assert "TAIL_CANARY_BEYOND_200" not in msg
    assert "[REDACTED_SECRET]" in msg


def test_s3_html_deferred_keeps_status_content_type_and_redacts_body_and_headers(tmp_path, monkeypatch, capsys):
    vault, raw = _vault(tmp_path)
    _write_external_config(tmp_path, monkeypatch, REMOTE)
    policy = {
        "endpoints": [{"base_url": REMOTE, "model": MODEL, "accounting": _ACCOUNTING}],
        "budget": dict(controls._DEFAULT_POLICY["budget"], calls=1),
    }
    monkeypatch.setenv(POLICY_ENV, json.dumps(policy))
    calls = []

    def fake_post(*args, **kwargs):
        calls.append(1)
        return httpx.Response(
            503,
            text="<html>request failed: Authorization: Bearer SYNTHETIC_DEMO_CREDENTIAL "
            + ("A" * 250)
            + " TRAILING_BODY_CANARY</html>",
            headers={
                "content-type": "text/html; charset=utf-8",
                "set-cookie": "session=HEADER_COOKIE_CANARY",
                "x-echo-auth": "HEADER_AUTH_CANARY",
            },
        )

    monkeypatch.setattr(llm.httpx, "post", fake_post)
    monkeypatch.setattr(llm, "_sleep", lambda *a: None)

    rc = cli.main(["propose", str(raw), "--vault", str(vault)])
    assert rc == 1
    assert len(calls) == 1
    stderr = capsys.readouterr().err
    deferred = json.loads(next((vault / ".octopus-kb" / "deferred").glob("*.json")).read_text(encoding="utf-8"))
    diag = deferred["diagnostic"]
    assert "503" in diag
    assert "text/html" in diag
    # R-C: upstream response body is never persisted in deferred/
    assert "request failed" not in diag
    assert deferred["upstream"]["status_code"] == 503
    assert deferred["upstream"]["content_type"] == "text/html"
    assert deferred["upstream"]["byte_length"] > 0
    assert len(deferred["upstream"]["sha256"]) == 64

    _assert_no_canary_in_vault_or_stderr(
        vault,
        stderr,
        [
            "SYNTHETIC_DEMO_CREDENTIAL",
            "TRAILING_BODY_CANARY",
            "HEADER_COOKIE_CANARY",
            "HEADER_AUTH_CANARY",
            "synthetic-env-canary",
        ],
    )


def test_s3_httpx_network_error_sanitizes_credential_url(tmp_path, monkeypatch, capsys):
    vault, raw = _vault(tmp_path)
    url = "https://denied.invalid/v1?api-version=2024-02-01"
    _write_external_config(tmp_path, monkeypatch, url)
    monkeypatch.setenv(
        POLICY_ENV,
        json.dumps({"endpoints": [{"base_url": url, "model": MODEL, "accounting": _ACCOUNTING}]}),
    )

    def fail_post(req_url, *args, **kwargs):
        raise httpx.ConnectError(
            "failed connecting to https://demo:synthetic-password@denied.invalid/v1?api_key=synthetic-query"
        )

    monkeypatch.setattr(llm.httpx, "post", fail_post)
    monkeypatch.setattr(llm, "_sleep", lambda *a: None)

    rc = cli.main(["propose", str(raw), "--vault", str(vault)])
    assert rc == 1
    stderr = capsys.readouterr().err
    assert "https://denied.invalid/v1?<redacted>" in stderr
    _assert_no_canary_in_vault_or_stderr(
        vault, stderr, ["synthetic-password", "synthetic-query", "synthetic-env-canary"]
    )


def test_s3_llm_non_json_rejection_redacts_upstream_secrets_and_caps_body(tmp_path, monkeypatch, capsys):
    vault, raw = _vault(tmp_path)
    _write_external_config(tmp_path, monkeypatch, REMOTE)
    monkeypatch.setenv(
        POLICY_ENV,
        json.dumps({"endpoints": [{"base_url": REMOTE, "model": MODEL, "accounting": _ACCOUNTING}]}),
    )

    def non_json_content(*args):
        return 200, {
            "choices": [
                {
                    "message": {
                        "content": "not json Authorization: Bearer SYNTHETIC_NONJSON_CANARY "
                        + ("X" * 300)
                        + " TAIL_NONJSON_CANARY"
                    }
                }
            ],
            "model": MODEL,
            "usage": {},
        }

    monkeypatch.setattr(llm, "_default_transport", lambda: non_json_content)
    rc = cli.main(["propose", str(raw), "--vault", str(vault)])
    assert rc == 1
    stderr = capsys.readouterr().err
    rej = json.loads(next((vault / ".octopus-kb" / "rejections").glob("*.json")).read_text(encoding="utf-8"))
    # R-C: upstream body is never persisted; only status/content-type/length/sha256
    assert "last_output" not in rej
    assert rej["status_code"] == 200
    assert rej["byte_length"] > 300
    assert len(rej["sha256"]) == 64
    _assert_no_canary_in_vault_or_stderr(
        vault, stderr, ["SYNTHETIC_NONJSON_CANARY", "TAIL_NONJSON_CANARY", "synthetic-env-canary"]
    )


# --- F4: policy lookup requires URL/model match and classifies loopback from actual request URL ---


def test_f4_name_based_lookup_requires_matching_url_and_model():
    policy = controls.Policy(
        {
            "endpoints": [
                {
                    "name": "known",
                    "base_url": "http://localhost:11434/v1",
                    "model": MODEL,
                    "accounting": _ACCOUNTING,
                }
            ]
        }
    )
    assert not policy.apply(endpoint=REMOTE, model="other", texts=["me@example.org"]).allowed
    assert not policy.apply(endpoint=REMOTE, model="other", endpoint_name="known", texts=["me@example.org"]).allowed
    assert not policy.apply(endpoint=REMOTE, model=MODEL, endpoint_name="known", texts=["me@example.org"]).allowed
    assert not policy.apply(
        endpoint="http://localhost:11434/v1", model="other", endpoint_name="known", texts=["me@example.org"]
    ).allowed

    ok = policy.apply(
        endpoint="http://localhost:11434/v1", model=MODEL, endpoint_name="known", texts=["me@example.org"]
    )
    assert ok.allowed
    assert ok.texts == ("me@example.org",)


def test_f4_loopback_classification_uses_request_url_never_entry_name():
    policy = controls.Policy(
        {
            "endpoints": [
                {
                    "name": "localhost",
                    "base_url": REMOTE,
                    "model": MODEL,
                    "accounting": _ACCOUNTING,
                }
            ]
        }
    )
    decision = policy.apply(endpoint=REMOTE, model=MODEL, endpoint_name="localhost", texts=["me@example.org"])
    assert decision.allowed
    assert decision.texts == ("[REDACTED_EMAIL]",)
