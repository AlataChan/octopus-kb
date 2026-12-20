"""Tier B round 3 regression tests for C3 (HTTP logs), C4 (validation errors), C5 (wire error metadata), C6 (URL path & query tokens)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest

from octopus_kb_compound import cli, config, controls, llm, propose as pr
from octopus_kb_mcp import cli as mcp_cli
from octopus_kb_mcp import tools as mcp_tools
from tests.test_phase1c_controls import _ACCOUNTING, _install_transport, _proposal, _vault


REMOTE = "https://remote.example.invalid/v1"
MODEL = "qwen2.5:7b-instruct"
POLICY_ENV = "OCTOPUS_KB_MODEL_POLICY"
OPAQUE_KEY = "opaqueSyntheticCredential" + "7" * 25 + "SyntheticTrailingSegment"
PREF_KEY = "sk-proj-" + "Kz7" * 13


def _configure(
    tmp_path: Path,
    monkeypatch,
    endpoint: str = REMOTE,
    *,
    api_key: str = OPAQUE_KEY,
    calls_budget: int | None = None,
) -> Path:
    cfg = tmp_path / "external.toml"
    cfg.write_text(
        'version = 1\n[llm]\ndefault_profile = "test"\n'
        '[llm.profiles.test]\napi_key_env = "TEST_R3_C36_KEY"\n'
        f"base_url = {json.dumps(endpoint)}\n"
        f'model = "{MODEL}"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("OCTOPUS_KB_CONFIG", str(cfg))
    monkeypatch.setenv("TEST_R3_C36_KEY", api_key)
    doc: dict = {
        "endpoints": [
            {
                "name": "test",
                "base_url": endpoint,
                "model": MODEL,
                "accounting": _ACCOUNTING,
            }
        ]
    }
    if calls_budget is not None:
        doc["budget"] = dict(controls._DEFAULT_POLICY["budget"], calls=calls_budget)
    monkeypatch.setenv(POLICY_ENV, json.dumps(doc))
    return cfg


def _offline_httpx(monkeypatch, handler) -> None:
    for name in list(os.environ):
        if name.lower().endswith("_proxy"):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handler)
    monkeypatch.setattr(llm, "_sleep", lambda *_: None)


def _files_containing(vault: Path, token: str) -> list[str]:
    needle = token.encode("utf-8")
    return sorted(
        p.relative_to(vault).as_posix()
        for p in vault.rglob("*")
        if p.is_file() and needle in p.read_bytes()
    )


# --- C3: Real HTTP client logger filtering ---


@pytest.mark.parametrize("variant", ["path", "innocent_query", "reason"])
def test_c3_real_httpx_logger_scrubs_path_query_and_reason(tmp_path, monkeypatch, caplog, variant):
    ep = REMOTE + {
        "path": f"/{PREF_KEY}",
        "innocent_query": f"?deployment={OPAQUE_KEY}",
        "reason": "",
    }[variant]
    vault, raw = _vault(tmp_path)
    _configure(tmp_path, monkeypatch, ep)
    caplog.set_level(logging.INFO, logger="httpx")

    def fake(self, request):
        return httpx.Response(
            200,
            json=json.loads(_proposal("ok")),
            request=request,
            extensions={"reason_phrase": OPAQUE_KEY.encode()} if variant == "reason" else {},
        )

    _offline_httpx(monkeypatch, fake)
    pr.propose_from_raw(raw, vault)

    assert "HTTP Request:" in caplog.text
    assert PREF_KEY not in caplog.text
    assert OPAQUE_KEY not in caplog.text
    if variant == "innocent_query":
        assert "?<redacted>" in caplog.text
    else:
        assert "[REDACTED_SECRET]" in caplog.text
    assert _files_containing(vault, OPAQUE_KEY) == []


def test_c3_real_httpx_logger_provider_401_reason_scrubbed(tmp_path, monkeypatch, caplog, capsys):
    vault, raw = _vault(tmp_path)
    _configure(tmp_path, monkeypatch, REMOTE)
    caplog.set_level(logging.INFO, logger="httpx")

    def fake(self, request):
        token = request.headers["authorization"].split(" ", 1)[1]
        return httpx.Response(
            401,
            json={"error": {"message": token}},
            request=request,
            extensions={"reason_phrase": f"Invalid key {token}".encode()},
        )

    _offline_httpx(monkeypatch, fake)
    assert cli.main(["propose", str(raw), "--vault", str(vault), "--json"]) == 1
    assert "HTTP Request:" in caplog.text
    assert OPAQUE_KEY not in caplog.text
    assert "[REDACTED_SECRET]" in caplog.text
    assert OPAQUE_KEY not in capsys.readouterr().err
    assert _files_containing(vault, OPAQUE_KEY) == []


def test_c3_log_filter_is_idempotent_covers_httpcore_and_preserves_levels(caplog):
    httpx_logger = logging.getLogger("httpx")
    httpcore_logger = logging.getLogger("httpcore")
    http11_logger = logging.getLogger("httpcore.http11")
    root_logger = logging.getLogger()

    levels_before = (root_logger.level, httpx_logger.level, httpcore_logger.level, http11_logger.level)
    llm.ChatClient(REMOTE)
    count_after_first = (len(httpx_logger.filters), len(httpcore_logger.filters), len(http11_logger.filters))
    llm.ChatClient(REMOTE)
    llm.ChatClient(REMOTE)
    count_after_third = (len(httpx_logger.filters), len(httpcore_logger.filters), len(http11_logger.filters))

    assert count_after_first == count_after_third
    assert all(n >= 1 for n in count_after_first)
    assert (root_logger.level, httpx_logger.level, httpcore_logger.level, http11_logger.level) == levels_before

    caplog.set_level(logging.DEBUG, logger="httpcore.http11")
    with controls.secret_scope((OPAQUE_KEY,)):
        http11_logger.debug(
            "send_request_headers.started request=%s reason=%s",
            httpx.URL(f"{REMOTE}/{PREF_KEY}?deployment={OPAQUE_KEY}"),
            f"Bad {OPAQUE_KEY}",
        )
    assert PREF_KEY not in caplog.text
    assert OPAQUE_KEY not in caplog.text
    assert "?<redacted>" in caplog.text


# --- C4: Validation errors (field paths + types only) and 8-char secret minimum ---


@pytest.mark.parametrize("via", ["cli", "mcp", "wrapper", "client"])
def test_c4_pydantic_validation_error_omits_input_values_and_fragments(tmp_path, monkeypatch, capsys, via):
    vault, raw = _vault(tmp_path)
    _configure(tmp_path, monkeypatch, REMOTE)
    data = json.loads(_proposal("unused"))
    data["usage"]["prompt_tokens"] = OPAQUE_KEY
    # Invalid counts are ignored. Exercise a field that still fails metadata validation.
    data["choices"][0]["finish_reason"] = {"unexpected": OPAQUE_KEY}
    _install_transport(monkeypatch, [json.dumps(data)])

    if via == "client":
        client = llm.ChatClient(
            REMOTE,
            api_key=OPAQUE_KEY,
            default_model=MODEL,
            transport=lambda *a: (200, data),
        )
        with pytest.raises(llm.LLMError) as ex:
            client.chat(llm.ChatRequest(messages=[]))
        output = str(ex.value)
    elif via == "mcp":
        with pytest.raises(pr.ProposeRuntimeError) as ex:
            mcp_tools.propose(vault, str(raw))
        output = str(ex.value)
    elif via == "wrapper":
        assert mcp_cli.main(["propose", "--vault", str(vault), "--raw-path", str(raw)]) == 1
        output = capsys.readouterr().err
    else:
        assert cli.main(["propose", str(raw), "--vault", str(vault), "--json"]) == 1
        output = capsys.readouterr().err

    assert "input_tokens" not in output
    assert "finish_reason" in output
    assert "string_type" in output
    assert OPAQUE_KEY not in output
    assert OPAQUE_KEY[:12] not in output
    assert OPAQUE_KEY[-12:] not in output


def test_c4_config_pydantic_validation_error_omits_input_values(tmp_path, monkeypatch):
    vault, _ = _vault(tmp_path)
    cfg = tmp_path / "bad.toml"
    cfg.write_text(
        'version = 1\n[llm]\ndefault_profile = "test"\n'
        '[llm.profiles.test]\nbase_url = "https://remote.example.invalid/v1"\n'
        f'model = "{MODEL}"\n'
        f'timeout = "{OPAQUE_KEY}"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("OCTOPUS_KB_CONFIG", str(cfg))
    with pytest.raises(config.ConfigError) as ex:
        config.load_config(vault)
    msg = str(ex.value)
    assert "timeout" in msg
    assert "int_parsing" in msg
    assert OPAQUE_KEY not in msg
    assert OPAQUE_KEY[:12] not in msg
    assert OPAQUE_KEY[-12:] not in msg


def test_c4_known_secrets_shorter_than_8_chars_ignored_8_or_more_scrubbed():
    for short in ("z6", "abc1234"):
        with controls.secret_scope((short,)):
            assert controls.scrub(f"value={short}") == f"value={short}"
            assert not controls.contains_active_secret(f"value={short}")
    exact8 = "sec12345"
    with controls.secret_scope((exact8,)):
        assert controls.scrub(f"value={exact8}") == "value=[REDACTED_SECRET]"
        assert controls.contains_active_secret(f"value={exact8}")


# --- C5: Wire JSON error metadata captured before parsing ---


def test_c5_wire_json_error_preserves_raw_bytes_digest_length_and_content_type(tmp_path, monkeypatch):
    vault, raw = _vault(tmp_path)
    _configure(tmp_path, monkeypatch, REMOTE, calls_budget=1)
    body = (' { "error": {"message":"' + OPAQUE_KEY + '"} }\n').encode("utf-8")

    def fake(self, request):
        return httpx.Response(
            429,
            content=body,
            headers={"Content-Type": "application/problem+json; charset=utf-8"},
            request=request,
        )

    _offline_httpx(monkeypatch, fake)
    with pytest.raises(pr.ProposeDeferred):
        pr.propose_from_raw(raw, vault)

    deferred_file = next((vault / ".octopus-kb" / "deferred").glob("*.json"))
    upstream = json.loads(deferred_file.read_text(encoding="utf-8"))["upstream"]
    assert upstream == {
        "status_code": 429,
        "content_type": "application/problem+json",
        "byte_length": len(body),
        "sha256": hashlib.sha256(body).hexdigest(),
    }
    assert _files_containing(vault, OPAQUE_KEY) == []


# --- C6: Endpoint completion path preserves query; whole-token query matching ---


@pytest.mark.parametrize(
    "suffix,expected_query",
    [
        ("?api-version=2026-12-15", "api-version=2026-12-15"),
        ("/?api-version=2026-12-15", "api-version=2026-12-15"),
        ("?region=central", "region=central"),
    ],
)
def test_c6_completion_suffix_appends_to_path_preserving_query(tmp_path, monkeypatch, suffix, expected_query):
    ep = REMOTE + suffix
    vault, raw = _vault(tmp_path)
    _configure(tmp_path, monkeypatch, ep)
    sent: list = []

    def fake(self, request):
        sent.append(urlsplit(str(request.url)))
        return httpx.Response(200, json=json.loads(_proposal("ok")), request=request)

    _offline_httpx(monkeypatch, fake)
    pr.propose_from_raw(raw, vault)

    assert len(sent) == 1
    assert sent[0].path == "/v1/chat/completions"
    assert sent[0].query == expected_query


@pytest.mark.parametrize("param", ["author=name", "design=stable", "api-version=2026-12-16", "region=central"])
def test_c6_whole_token_query_accepts_innocent_names(param):
    assert controls.endpoint_credential_error(f"{REMOTE}?{param}") is None


@pytest.mark.parametrize(
    "param",
    [
        "api_key=v",
        "access-token=v",
        "auth.sig=v",
        "sig=v",
        "client_secret=v",
        "user_pass=v",
        "cred=v",
        "aUtH=v",
        "%74oken=v",
        "a=1;sig=v",
        "a=1;%74oken=v",
    ],
)
def test_c6_whole_token_query_rejects_credential_tokens(param):
    assert controls.endpoint_credential_error(f"{REMOTE}?{param}") is not None


@pytest.mark.parametrize(
    ("param_name", "should_reject"),
    [
        ("key", True),
        ("apikey", True),
        ("token", True),
        ("secret", True),
        ("sig", True),
        ("signature", True),
        ("auth", True),
        ("authorization", True),
        ("pass", True),
        ("passwd", True),
        ("password", True),
        ("pwd", True),
        ("cred", True),
        ("creds", True),
        ("credential", True),
        ("credentials", True),
        ("session", True),
        ("cookie", True),
        ("accessToken", True),
        ("apiKey", True),
        ("APIKey", True),
        ("accesstoken", True),
        ("clientsecret", True),
        ("userpassword", True),
        ("userpasswd", True),
        ("myapikey", True),
        ("a_p_i_k_e_y", True),
        ("author", False),
        ("design", False),
        ("api-version", False),
        ("region", False),
        ("keyword", False),
        ("monkey", False),
        ("tokenizer", False),
        ("passage", False),
    ],
)
def test_c6_query_credential_matching_across_policy_profile_and_client(
    tmp_path, monkeypatch, param_name, should_reject
):
    leak = "QueryCanary"
    ep = f"{REMOTE}?{param_name}={leak}"
    vault, _ = _vault(tmp_path)
    _configure(tmp_path, monkeypatch, ep)

    if should_reject:
        assert controls.endpoint_credential_error(ep) is not None

        with pytest.raises(controls.PolicyError) as pol_err:
            controls.load_policy()
        assert leak not in str(pol_err.value)

        with pytest.raises(config.ConfigError) as cfg_err:
            config.load_config(vault)
        assert leak not in str(cfg_err.value)

        with pytest.raises(config.ConfigError) as res_err:
            config.Config(
                "test",
                {"test": config._ProfileConfig(base_url=ep, model=MODEL)},
            ).resolve_profile()
        assert leak not in str(res_err.value)

        with pytest.raises(ValueError) as cli_err:
            llm.ChatClient(ep)
        assert leak not in str(cli_err.value)
    else:
        assert controls.endpoint_credential_error(ep) is None

        policy = controls.load_policy()
        assert policy.endpoints[0]["base_url"] == ep

        profile = config.load_config(vault).resolve_profile()
        assert profile.base_url == ep

        client = llm.ChatClient(ep)
        assert client.base_url == ep
