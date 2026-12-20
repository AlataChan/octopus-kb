"""Tier B round 2 regression tests for R-C (single diagnostic boundary) and R-D (credential-free endpoints)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import traceback
from pathlib import Path

import httpx
import pytest

from octopus_kb_compound import cli, config, controls, llm, propose as pr
from octopus_kb_mcp import cli as mcp_cli
from octopus_kb_mcp import tools as mcp_tools
from tests.test_phase1c_controls import _ACCOUNTING, _install_transport, _proposal, _vault


REMOTE = "https://remote.example.invalid/v1"
LOOPBACK = "http://127.0.0.1:11434/v1"
MODEL = "qwen2.5:7b-instruct"
POLICY_ENV = "OCTOPUS_KB_MODEL_POLICY"
API_KEY = "synthetic-opaque-api-canary"
KEY_CANARY = "sk-proj-SYNTHETICKey123456789_"
URL_CANARY = "https://u:PWCanary@host.invalid/v1?key=QueryCanary"
ALL_CANARIES = [API_KEY, KEY_CANARY, "PWCanary", "QueryCanary", "TAILCanary"]


def _configure(
    tmp_path: Path,
    vault: Path,
    monkeypatch,
    endpoint: str,
    *,
    allowlist: bool = True,
    calls_budget: int | None = None,
    mode=None,
) -> Path:
    cfg = tmp_path / "external_config.toml"
    cfg.write_text(
        'version = 1\n[llm]\ndefault_profile = "test"\n'
        '[llm.profiles.test]\napi_key_env = "TEST_R2_CD_KEY"\n'
        f"base_url = {json.dumps(endpoint)}\n"
        f'model = "{MODEL}"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("OCTOPUS_KB_CONFIG", str(cfg))
    monkeypatch.setenv("TEST_R2_CD_KEY", API_KEY)
    if allowlist:
        ep: dict = {"name": "test", "base_url": endpoint, "model": MODEL, "accounting": _ACCOUNTING}
        if mode is not None:
            ep["text_f4"] = mode
        doc: dict = {"endpoints": [ep]}
        if calls_budget is not None:
            doc["budget"] = dict(controls._DEFAULT_POLICY["budget"], calls=calls_budget)
        monkeypatch.setenv(POLICY_ENV, json.dumps(doc))
    else:
        monkeypatch.delenv(POLICY_ENV, raising=False)
    return cfg


def _assert_zero_canaries(
    vault: Path,
    *,
    outbound: str = "",
    stderr: str = "",
    logs: str = "",
    extra_text: str = "",
    canaries: list[str] = ALL_CANARIES,
    skip_paths: set[str] | None = None,
) -> None:
    skip = skip_paths or set()
    for canary in canaries:
        assert canary not in outbound, f"canary {canary!r} leaked in outbound payload"
        assert canary not in stderr, f"canary {canary!r} leaked to stderr: {stderr!r}"
        assert canary not in logs, f"canary {canary!r} leaked to logs: {logs!r}"
        assert canary not in extra_text, f"canary {canary!r} leaked in diagnostic text: {extra_text!r}"
    for path in vault.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(vault).as_posix()
        if rel in skip:
            continue
        data = path.read_bytes().decode("utf-8", errors="replace")
        for canary in canaries:
            assert canary not in data, f"canary {canary!r} persisted in vault file {rel}"


# --- Comprehensive canary sweep across both endpoint types & all outcomes ---


@pytest.mark.parametrize("endpoint", [LOOPBACK, REMOTE])
def test_rc_success_no_canaries_in_outbound_vault_stderr_or_httpx_logs(
    tmp_path, monkeypatch, capsys, caplog, endpoint
):
    vault, raw = _vault(tmp_path)
    _configure(tmp_path, vault, monkeypatch, endpoint)
    raw.write_text(f"Note with {KEY_CANARY} and {URL_CANARY}\n", encoding="utf-8")
    for name in list(os.environ):
        if name.lower().endswith("_proxy"):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "*")
    caplog.set_level(logging.INFO)

    captured_payloads: list[str] = []

    def fake_handle(self, request):
        captured_payloads.append(request.content.decode("utf-8"))
        return httpx.Response(200, json=json.loads(_proposal("ok")), request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", fake_handle)
    rc = cli.main(["propose", str(raw), "--vault", str(vault), "--json"])
    assert rc == 0
    out_err = capsys.readouterr()
    assert len(captured_payloads) == 1
    _assert_zero_canaries(
        vault,
        outbound=captured_payloads[0],
        stderr=out_err.err,
        logs=caplog.text,
        extra_text=out_err.out,
        skip_paths={"raw/demo.md"},
    )


@pytest.mark.parametrize("endpoint", [LOOPBACK, REMOTE])
def test_rc_policy_denial_no_canaries_anywhere(tmp_path, monkeypatch, capsys, caplog, endpoint):
    vault, raw = _vault(tmp_path)
    _configure(tmp_path, vault, monkeypatch, endpoint, allowlist=False)
    caplog.set_level(logging.INFO)
    calls = _install_transport(monkeypatch, [])
    rc = cli.main(["propose", str(raw), "--vault", str(vault), "--json"])
    assert rc == 1
    assert calls == []
    stderr = capsys.readouterr().err
    _assert_zero_canaries(vault, stderr=stderr, logs=caplog.text)


@pytest.mark.parametrize("endpoint", [LOOPBACK, REMOTE])
def test_rc_served_model_mismatch_and_path_secret_scrubbed(tmp_path, monkeypatch, capsys, caplog, endpoint):
    vault, raw = _vault(tmp_path)
    ep_with_path_secret = f"{endpoint}/{KEY_CANARY}"
    _configure(tmp_path, vault, monkeypatch, ep_with_path_secret)
    caplog.set_level(logging.INFO)
    data = json.loads(_proposal("unused"))
    data["model"] = "other-v2"
    _install_transport(monkeypatch, [json.dumps(data)])
    rc = cli.main(["propose", str(raw), "--vault", str(vault), "--json"])
    assert rc == 1
    stderr = capsys.readouterr().err
    assert "served_model_mismatch" in stderr
    assert "other-v2" in stderr
    _assert_zero_canaries(vault, stderr=stderr, logs=caplog.text)


@pytest.mark.parametrize("endpoint", [LOOPBACK, REMOTE])
@pytest.mark.parametrize("via", ["cli", "json", "mcp", "wrapper"])
def test_rc_invalid_served_model_sanitized_everywhere(tmp_path, monkeypatch, capsys, caplog, endpoint, via):
    vault, raw = _vault(tmp_path)
    _configure(tmp_path, vault, monkeypatch, endpoint)
    caplog.set_level(logging.INFO)
    data = json.loads(_proposal("unused"))
    data["model"] = f"{URL_CANARY} {KEY_CANARY} {'A' * 270}TAILCanary"
    _install_transport(monkeypatch, [json.dumps(data)])

    if via == "mcp":
        with pytest.raises(pr.ProposeRuntimeError) as err:
            mcp_tools.propose(vault, str(raw))
        diag = str(err.value)
        stderr = ""
    elif via == "wrapper":
        assert mcp_cli.main(["propose", "--vault", str(vault), "--raw-path", str(raw)]) == 1
        raw_err = capsys.readouterr().err
        obj = json.loads(raw_err)
        assert obj["ok"] is False
        diag = obj["error"]
        stderr = raw_err
    else:
        argv = ["propose", str(raw), "--vault", str(vault)] + (["--json"] if via == "json" else [])
        assert cli.main(argv) == 1
        stderr = capsys.readouterr().err
        diag = stderr

    assert "served_model_invalid" in diag
    assert "OCTOPUS_KB_MODEL_POLICY=" not in diag
    assert controls.INVALID_SERVED_MODEL in diag
    _assert_zero_canaries(vault, stderr=stderr, logs=caplog.text, extra_text=diag)


@pytest.mark.parametrize("endpoint", [LOOPBACK, REMOTE])
@pytest.mark.parametrize("status", [400, 401, 429, 503])
@pytest.mark.parametrize("kind", ["json", "html"])
def test_rc_4xx_5xx_echoed_key_never_persisted_and_always_scrubbed(
    tmp_path, monkeypatch, capsys, caplog, endpoint, status, kind
):
    vault, raw = _vault(tmp_path)
    _configure(tmp_path, vault, monkeypatch, endpoint, calls_budget=1)
    caplog.set_level(logging.INFO)

    def fake_transport(method, url, headers, body, timeout):
        echo = (
            f"Invalid API key: {headers['Authorization'].split()[1]} "
            f"{KEY_CANARY} {URL_CANARY} {'X' * 250} TAILCanary"
        )
        if kind == "json":
            return status, {"error": {"message": echo}}
        return status, llm._NonJsonBody(echo, content_type="text/html")

    monkeypatch.setattr(llm, "_default_transport", lambda: fake_transport)
    monkeypatch.setattr(llm, "_sleep", lambda *_: None)

    rc = cli.main(["propose", str(raw), "--vault", str(vault), "--json"])
    assert rc == 1
    stderr = capsys.readouterr().err
    _assert_zero_canaries(vault, stderr=stderr, logs=caplog.text)

    deferred_files = list((vault / ".octopus-kb" / "deferred").glob("*.json"))
    if status in (429, 503) and (kind == "json" or status >= 500):
        assert len(deferred_files) == 1
        rec = json.loads(deferred_files[0].read_text(encoding="utf-8"))
        assert str(status) in rec["diagnostic"]
        assert "Invalid API key" not in rec["diagnostic"]
        assert rec["upstream"]["status_code"] == status
        assert rec["upstream"]["content_type"] == ("application/json" if kind == "json" else "text/html")
        assert rec["upstream"]["byte_length"] > 0
        assert len(rec["upstream"]["sha256"]) == 64


@pytest.mark.parametrize("endpoint", [LOOPBACK, REMOTE])
@pytest.mark.parametrize("kind", ["list", "object"])
def test_rc_schema_rejection_stores_pointer_length_sha256_only(
    tmp_path, monkeypatch, capsys, caplog, endpoint, kind
):
    vault, raw = _vault(tmp_path)
    _configure(tmp_path, vault, monkeypatch, endpoint)
    caplog.set_level(logging.INFO)
    data = json.loads(_proposal("unused"))
    secret_val = f"{URL_CANARY} {KEY_CANARY} {'A' * 250}TAILCanary"
    payload_str = json.dumps([secret_val] if kind == "list" else {"operations": secret_val})
    data["choices"][0]["message"]["content"] = payload_str
    _install_transport(monkeypatch, [json.dumps(data)])

    rc = cli.main(["propose", str(raw), "--vault", str(vault), "--json"])
    assert rc == 1
    stderr = capsys.readouterr().err
    assert "schema invalid" in stderr
    _assert_zero_canaries(vault, stderr=stderr, logs=caplog.text)

    rej_files = list((vault / ".octopus-kb" / "rejections").glob("*-schema_invalid.json"))
    assert len(rej_files) == 1
    rej = json.loads(rej_files[0].read_text(encoding="utf-8"))
    assert "proposal" not in rej
    assert rej["byte_length"] == len(payload_str.encode("utf-8"))
    assert rej["sha256"] == hashlib.sha256(payload_str.encode("utf-8")).hexdigest()
    assert rej["error_paths"] == ([""] if kind == "list" else ["/operations"])


@pytest.mark.parametrize("field", ["usage", "finish"])
def test_rc_malformed_response_metadata_is_sanitized(tmp_path, monkeypatch, capsys, field):
    vault, raw = _vault(tmp_path)
    _configure(tmp_path, vault, monkeypatch, REMOTE)
    data = json.loads(_proposal("unused"))
    if field == "usage":
        data["usage"]["prompt_tokens"] = KEY_CANARY
    else:
        data["choices"][0]["finish_reason"] = {"x": KEY_CANARY}
    _install_transport(monkeypatch, [json.dumps(data)])

    rc = cli.main(["propose", str(raw), "--vault", str(vault), "--json"])
    captured = capsys.readouterr()
    if field == "usage":
        assert rc == 0  # Unusable counts leave the reservation in place.
        assert "malformed response metadata" not in captured.err
    else:
        assert rc == 1
        assert "malformed response metadata" in captured.err
    _assert_zero_canaries(vault, stderr=captured.err, extra_text=captured.out)


def test_rc_exception_raised_with_from_none_drops_raw_cause_chain(tmp_path, monkeypatch):
    vault, raw = _vault(tmp_path)
    _configure(tmp_path, vault, monkeypatch, REMOTE)

    def fail_transport(*args):
        raise httpx.ConnectError(f"failed: {URL_CANARY} {API_KEY}")

    monkeypatch.setattr(llm, "_default_transport", lambda: fail_transport)
    monkeypatch.setattr(llm, "_sleep", lambda *_: None)

    with pytest.raises(pr.ProposeRuntimeError) as err:
        pr.propose_from_raw(raw, vault)
    formatted = "".join(traceback.format_exception(err.value))
    assert err.value.__cause__ is None
    _assert_zero_canaries(vault, extra_text=formatted)


# --- R-D: Credential-free endpoints & non-echoing mode error ---


@pytest.mark.parametrize(
    "bad_url,leak",
    [
        ("https://user:PWCanary@host.invalid/v1", "PWCanary"),
        ("https://UserCanary@host.invalid/v1", "UserCanary"),
        ("https://host.invalid/v1?key=QueryCanary", "QueryCanary"),
        ("https://host.invalid/v1?api_key=QueryCanary", "QueryCanary"),
        ("https://host.invalid/v1?ACCESS_TOKEN=QueryCanary", "QueryCanary"),
        ("https://host.invalid/v1?client_secret=QueryCanary", "QueryCanary"),
        ("https://host.invalid/v1?sig=QueryCanary", "QueryCanary"),
        ("https://host.invalid/v1?auth=QueryCanary", "QueryCanary"),
        ("https://host.invalid/v1?passwd=QueryCanary", "QueryCanary"),
        ("https://host.invalid/v1?cred=QueryCanary", "QueryCanary"),
    ],
)
def test_rd_credentialed_urls_rejected_in_config_policy_and_client(tmp_path, monkeypatch, capsys, bad_url, leak):
    vault, raw = _vault(tmp_path)
    _configure(tmp_path, vault, monkeypatch, bad_url)
    calls = _install_transport(monkeypatch, [_proposal("never")])

    # Config load rejects, names profile, does not echo credential
    with pytest.raises(config.ConfigError) as cfg_err:
        config.load_config(vault)
    assert "test" in str(cfg_err.value)
    assert leak not in str(cfg_err.value)

    # Policy load rejects, names endpoint, does not echo credential
    with pytest.raises(controls.PolicyError) as pol_err:
        controls.load_policy()
    assert "test" in str(pol_err.value)
    assert leak not in str(pol_err.value)

    # Direct ChatClient rejects too
    with pytest.raises(ValueError) as cli_err:
        llm.ChatClient(bad_url)
    assert leak not in str(cli_err.value)

    # CLI exits 2 without calling transport or echoing value
    rc = cli.main(["propose", str(raw), "--vault", str(vault), "--json"])
    assert rc == 2
    assert calls == []
    stderr = capsys.readouterr().err
    assert "test" in stderr
    assert leak not in stderr


def test_rd_invalid_mode_error_names_field_without_echoing_value(tmp_path, monkeypatch, capsys):
    vault, raw = _vault(tmp_path)
    _configure(tmp_path, vault, monkeypatch, REMOTE, mode=URL_CANARY)
    calls = _install_transport(monkeypatch, [])
    rc = cli.main(["propose", str(raw), "--vault", str(vault), "--json"])
    assert rc == 2
    assert calls == []
    stderr = capsys.readouterr().err
    assert "text_f4" in stderr
    _assert_zero_canaries(vault, stderr=stderr)
