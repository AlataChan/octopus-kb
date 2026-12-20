"""Trial F1 RED-first tests: loopback bypasses env proxies, non-loopback uses proxy, safe proxy errors."""

from __future__ import annotations

import builtins
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import socket
import threading
import tomllib
from unittest.mock import Mock
from urllib.parse import urlsplit
import urllib.request

import httpx
import pytest

from octopus_kb_compound import cli, llm
from octopus_kb_compound.llm import ChatClient, ChatRequest, LLMError, LLMNetworkError
from octopus_kb_compound.controls import request_digest
from octopus_kb_compound.propose import ProposeDeferred, ProposeRuntimeError, propose_from_raw

REPO_ROOT = Path(__file__).resolve().parents[1]
_ACCOUNTING = {
    "byte_bounded": True,
    "per_message_overhead": 8,
    "per_request_overhead": 16,
    "image_cost": 1105,
    "max_image_dimension": 2048,
}


def _make_model_server(served_model: str = "qwen2.5:7b-instruct"):
    hits: list[dict] = []

    class _ModelHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw_body = self.rfile.read(length)
            hits.append({"path": self.path, "body": json.loads(raw_body.decode("utf-8"))})
            proposal_reply = {
                "operations": [
                    {
                        "op": "append_log",
                        "path": "wiki/LOG.md",
                        "entry": "2026-12-19: f1 proxy test",
                        "rationale": "proxy test",
                        "confidence": 1.0,
                    }
                ]
            }
            payload = {
                "choices": [{"message": {"content": json.dumps(proposal_reply)}, "finish_reason": "stop"}],
                "model": served_model,
                "usage": {"prompt_tokens": 10, "completion_tokens": 10},
            }
            encoded = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _ModelHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, hits


def _make_forwarding_proxy_server(target_port: int):
    hits: list[dict] = []

    class _ProxyHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw_body = self.rfile.read(length)
            hits.append({"path": self.path, "host": self.headers.get("Host")})
            parsed = urlsplit(self.path)
            forward_path = parsed.path or "/v1/chat/completions"
            if parsed.query:
                forward_path = f"{forward_path}?{parsed.query}"
            req = urllib.request.Request(
                f"http://127.0.0.1:{target_port}{forward_path}",
                data=raw_body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=5) as resp:
                resp_bytes = resp.read()
                self.send_response(resp.status)
                self.send_header("Content-Type", resp.headers.get("Content-Type", "application/json"))
                self.send_header("Content-Length", str(len(resp_bytes)))
                self.end_headers()
                self.wfile.write(resp_bytes)

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _ProxyHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, hits


def _clear_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in list(os.environ):
        if var.lower() in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}:
            monkeypatch.delenv(var)


def _seed_vault(tmp_path: Path, *, base_url: str, model: str = "qwen2.5:7b-instruct") -> tuple[Path, Path]:
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / "raw").mkdir(parents=True)
    (vault / ".octopus-kb").mkdir(parents=True)
    (vault / "AGENTS.md").write_text(
        '---\ntitle: "AGENTS"\ntype: note\nlang: en\nrole: schema\nlayer: wiki\nsummary: "Schema."\n---\n# Schema\n',
        encoding="utf-8",
    )
    (vault / "wiki" / "INDEX.md").write_text(
        '---\ntitle: "INDEX"\ntype: note\nlang: en\nrole: index\nlayer: wiki\nsummary: "Index."\n---\n# Index\n',
        encoding="utf-8",
    )
    (vault / "wiki" / "LOG.md").write_text(
        '---\ntitle: "LOG"\ntype: log\nlang: en\nrole: log\nlayer: wiki\nsummary: "Log."\n---\n# Log\n',
        encoding="utf-8",
    )
    raw = vault / "raw" / "note.md"
    raw.write_text(
        '---\ntitle: "Note"\ntype: raw_source\nlang: en\nrole: raw_source\nlayer: source\n---\nSynthetic trial body.\n',
        encoding="utf-8",
    )
    (vault / ".octopus-kb" / "config.toml").write_text(
        f'version = 1\n\n[llm]\ndefault_profile = "test"\n\n[llm.profiles.test]\nbase_url = "{base_url}"\nmodel = "{model}"\nmax_retries = 2\n',
        encoding="utf-8",
    )
    return vault, raw


def test_f1_pyproject_declares_httpx_socks():
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = data["project"]["dependencies"]
    assert any(spec.startswith("httpx[socks]>=0.27") for spec in deps), deps


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
@pytest.mark.parametrize("include_socks_all_proxy", [True, False])
def test_f1_loopback_bypasses_all_env_proxies_and_reaches_only_model(
    tmp_path, monkeypatch, host, include_socks_all_proxy
):
    _clear_proxy_env(monkeypatch)
    model_srv, model_hits = _make_model_server()
    proxy_srv, proxy_hits = _make_forwarding_proxy_server(model_srv.server_port)
    try:
        base_url = f"http://{host}:{model_srv.server_port}/v1"
        proxy_url = f"http://127.0.0.1:{proxy_srv.server_port}"
        monkeypatch.setenv("HTTP_PROXY", proxy_url)
        monkeypatch.setenv("HTTPS_PROXY", f"http://bob:password@127.0.0.1:{proxy_srv.server_port}")
        if include_socks_all_proxy:
            monkeypatch.setenv("ALL_PROXY", f"socks5://user:LoopbackSecret99@127.0.0.1:{proxy_srv.server_port}")
        monkeypatch.setenv(
            "OCTOPUS_KB_MODEL_POLICY",
            json.dumps(
                {
                    "endpoints": [
                        {
                            "name": "test",
                            "base_url": base_url,
                            "model": "qwen2.5:7b-instruct",
                            "accounting": _ACCOUNTING,
                        }
                    ]
                }
            ),
        )
        vault, raw = _seed_vault(tmp_path, base_url=base_url)
        raw = raw.rename(raw.with_name("password-reset.md"))

        result = propose_from_raw(raw, vault)
        assert (vault / result.path).is_file()
        assert len(model_hits) == 1
        assert "raw/password-reset.md" in model_hits[0]["body"]["messages"][0]["content"]
        assert len(proxy_hits) == 0, f"loopback call leaked to proxy: {proxy_hits}"
    finally:
        proxy_srv.shutdown()
        proxy_srv.server_close()
        model_srv.shutdown()
        model_srv.server_close()


def test_f1_non_loopback_endpoint_still_uses_env_proxy(tmp_path, monkeypatch):
    _clear_proxy_env(monkeypatch)
    model_srv, model_hits = _make_model_server(served_model="remote-model")
    proxy_srv, proxy_hits = _make_forwarding_proxy_server(model_srv.server_port)
    try:
        remote_url = f"http://nonloopback.invalid:{model_srv.server_port}/v1"
        proxy_url = f"http://127.0.0.1:{proxy_srv.server_port}"
        monkeypatch.setenv("HTTP_PROXY", proxy_url)
        monkeypatch.setenv(
            "OCTOPUS_KB_MODEL_POLICY",
            json.dumps(
                {
                    "endpoints": [
                        {
                            "name": "test",
                            "base_url": remote_url,
                            "model": "remote-model",
                            "accounting": _ACCOUNTING,
                        }
                    ]
                }
            ),
        )
        vault, raw = _seed_vault(tmp_path, base_url=remote_url, model="remote-model")

        result = propose_from_raw(raw, vault)
        assert (vault / result.path).is_file()
        assert len(proxy_hits) == 1
        assert len(model_hits) == 1
        assert proxy_hits[0]["path"].startswith(f"http://nonloopback.invalid:{model_srv.server_port}/")
    finally:
        proxy_srv.shutdown()
        proxy_srv.server_close()
        model_srv.shutdown()
        model_srv.server_close()


@pytest.fixture
def counted_post(monkeypatch):
    post = Mock(wraps=httpx.post)
    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(llm, "_sleep", lambda _: pytest.fail("unexpected retry"))
    return post


@pytest.mark.parametrize(
    "env_var,bad_proxy",
    [
        ("HTTP_PROXY", "not_a_url://alice:SuperSecretProxyPw99@proxy.invalid:8080"),
        ("HTTP_PROXY", "bogus://alice:SuperSecretProxyPw99@proxy.invalid:8080"),
        ("HTTP_PROXY", "http://alice:SuperSecretProxyPw99"),
        ("Https_Proxy", "bogus://alice:SuperSecretProxyPw99@proxy.invalid:8080"),
        ("ALL_PROXY", "http://alice:SuperSecretProxyPw99@proxy.invalid:notaport"),
    ],
)
def test_f1_broken_proxy_url_with_password_gives_one_line_error_without_password(
    tmp_path, monkeypatch, capsys, env_var, bad_proxy, counted_post
):
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv(env_var, bad_proxy)
    remote_url = "http://nonloopback.invalid/v1"
    monkeypatch.setenv(
        "OCTOPUS_KB_MODEL_POLICY",
        json.dumps(
            {
                "endpoints": [
                    {
                        "name": "test",
                        "base_url": remote_url,
                        "model": "remote-model",
                        "accounting": _ACCOUNTING,
                    }
                ]
            }
        ),
    )

    client = ChatClient(base_url=remote_url, default_model="remote-model", max_retries=2)
    with pytest.raises(LLMNetworkError) as caught:
        client.chat(ChatRequest(messages=[{"role": "user", "content": "hi"}]))
    assert counted_post.call_count == 1
    assert caught.value.retryable is False
    msg = str(caught.value)
    assert "\n" not in msg and "\r" not in msg
    assert "SuperSecretProxyPw99" not in msg
    assert "alice" not in msg

    vault, raw = _seed_vault(tmp_path, base_url=remote_url, model="remote-model")
    rc = cli.main(["propose", str(raw), "--vault", str(vault)])
    captured = capsys.readouterr()
    assert counted_post.call_count == 2  # one direct call and one CLI call
    assert rc == 1
    lines = [line for line in captured.err.splitlines() if line.strip()]
    assert len(lines) == 1, captured.err
    assert "Traceback" not in captured.err
    assert "SuperSecretProxyPw99" not in captured.err
    assert "alice" not in captured.err


def test_f1_missing_socksio_gives_one_line_llm_network_error_and_exit_1(tmp_path, monkeypatch, capsys, counted_post):
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("ALL_PROXY", "socks5://alice:SocksSecretPw88@proxy.invalid:1080")
    remote_url = "http://nonloopback.invalid/v1"
    monkeypatch.setenv(
        "OCTOPUS_KB_MODEL_POLICY",
        json.dumps(
            {
                "endpoints": [
                    {
                        "name": "test",
                        "base_url": remote_url,
                        "model": "remote-model",
                        "accounting": _ACCOUNTING,
                    }
                ]
            }
        ),
    )

    real_import = builtins.__import__

    def block_socksio(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "socksio" or name.startswith("socksio."):
            raise ImportError("No module named 'socksio'")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", block_socksio)

    client = ChatClient(base_url=remote_url, default_model="remote-model", max_retries=2)
    with pytest.raises(LLMNetworkError) as caught:
        client.chat(ChatRequest(messages=[{"role": "user", "content": "hi"}]))
    assert counted_post.call_count == 1
    assert caught.value.retryable is False
    msg = str(caught.value)
    assert "\n" not in msg and "\r" not in msg
    assert "SocksSecretPw88" not in msg
    assert "alice" not in msg

    vault, raw = _seed_vault(tmp_path, base_url=remote_url, model="remote-model")
    rc = cli.main(["propose", str(raw), "--vault", str(vault)])
    captured = capsys.readouterr()
    assert counted_post.call_count == 2
    assert rc == 1
    lines = [line for line in captured.err.splitlines() if line.strip()]
    assert len(lines) == 1, captured.err
    assert "Traceback" not in captured.err
    assert "SocksSecretPw88" not in captured.err
    assert "alice" not in captured.err
    assert "proxy" in captured.err.lower()


def _assert_no_secret_in_control_dir(vault: Path, fragments: list[str]) -> None:
    ctrl = vault / ".octopus-kb"
    for path in ctrl.rglob("*"):
        if path.is_file():
            content = path.read_text(encoding="utf-8", errors="replace")
            for frag in fragments:
                assert frag not in content, f"secret fragment {frag!r} leaked into {path}"


@pytest.mark.parametrize("endpoint_kind", ["loopback", "remote"])
@pytest.mark.parametrize("with_proxy_env", [False, True])
def test_a1_curly_quote_api_key_reports_header_error_without_key_or_proxy_blame(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, endpoint_kind: str, with_proxy_env: bool
):
    _clear_proxy_env(monkeypatch)
    if with_proxy_env:
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:8080")
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8080")

    curly_key = "sk-\u201cCurlyQuoteSecretCanary999"
    forbidden = [curly_key, "CurlyQuoteSecretCanary999", "CurlyQuote", "\u201c", "position", "ordinal", "10", "11"]
    monkeypatch.setenv("A1_CURLY_KEY", curly_key)

    base_url = "http://127.0.0.1:11434/v1" if endpoint_kind == "loopback" else "https://api.example.invalid/v1"
    model = "qwen2.5:7b-instruct" if endpoint_kind == "loopback" else "remote-model"
    monkeypatch.setenv(
        "OCTOPUS_KB_MODEL_POLICY",
        json.dumps(
            {
                "endpoints": [
                    {
                        "name": "test",
                        "base_url": base_url,
                        "model": model,
                        "accounting": _ACCOUNTING,
                    }
                ]
            }
        ),
    )

    # Direct ChatClient check: non-retryable LLMError, no proxy blame, no key/position leak.
    client = ChatClient(base_url=base_url, api_key=curly_key, default_model=model, max_retries=2)
    with pytest.raises(LLMError) as caught:
        client.chat(ChatRequest(messages=[{"role": "user", "content": "hi"}]))
    assert not isinstance(caught.value, LLMNetworkError)
    assert caught.value.__cause__ is None
    msg = str(caught.value)
    assert "\n" not in msg and "\r" not in msg
    assert "api key" in msg.lower() or "header" in msg.lower()
    assert "not allowed" in msg.lower()
    assert "proxy" not in msg.lower()
    for frag in forbidden:
        assert frag not in msg, f"leaked {frag!r} in {msg!r}"

    # CLI propose check: exit 1, empty stdout, one-line stderr, no key in stdout/stderr/.octopus-kb.
    vault, raw = _seed_vault(tmp_path, base_url=base_url, model=model)
    (vault / ".octopus-kb" / "config.toml").write_text(
        f'version = 1\n\n[llm]\ndefault_profile = "test"\n\n[llm.profiles.test]\n'
        f'base_url = "{base_url}"\nmodel = "{model}"\napi_key_env = "A1_CURLY_KEY"\nmax_retries = 2\n',
        encoding="utf-8",
    )
    rc = cli.main(["propose", str(raw), "--vault", str(vault)])
    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == ""
    lines = [line for line in captured.err.splitlines() if line.strip()]
    assert len(lines) == 1, captured.err
    err_line = lines[0]
    assert "Traceback" not in captured.err
    assert "proxy" not in err_line.lower()
    assert "api key" in err_line.lower() or "header" in err_line.lower()
    assert "not allowed" in err_line.lower()
    for frag in forbidden:
        assert frag not in captured.out
        assert frag not in captured.err
    _assert_no_secret_in_control_dir(vault, [curly_key, "CurlyQuoteSecretCanary999", "\u201c"])


@pytest.mark.parametrize("endpoint_kind", ["loopback", "remote"])
@pytest.mark.parametrize("with_proxy_env", [False, True])
@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: ValueError("internal failure carrying NonProxySecretCanary777"),
        lambda: httpx.InvalidURL("http://u:NonProxySecretCanary777@bad.invalid:port"),
        lambda: UnicodeEncodeError("utf-8", "\ud800", 0, 1, "unencodable body"),
    ],
)
def test_a1_non_proxy_value_error_or_invalid_url_gives_neutral_one_line_error_without_credentials(
    monkeypatch: pytest.MonkeyPatch, endpoint_kind: str, with_proxy_env: bool, exc_factory
):
    _clear_proxy_env(monkeypatch)
    if with_proxy_env:
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:8080")
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8080")

    def boom(*args, **kwargs):
        raise exc_factory()

    monkeypatch.setattr(llm.httpx, "post", boom)
    base_url = "http://127.0.0.1:11434/v1" if endpoint_kind == "loopback" else "https://api.example.invalid/v1"
    client = ChatClient(base_url=base_url, default_model="m", max_retries=2)
    with pytest.raises(LLMError) as caught:
        client.chat(ChatRequest(messages=[{"role": "user", "content": "hi"}]))
    assert not isinstance(caught.value, LLMNetworkError)
    assert caught.value.__cause__ is None
    msg = str(caught.value)
    assert "\n" not in msg and "\r" not in msg
    assert "proxy" not in msg.lower()
    assert "HTTP_PROXY" not in msg
    assert "NonProxySecretCanary777" not in msg
    assert "header" not in msg.lower() and "api key" not in msg.lower()


@pytest.mark.parametrize("key", ["DemoAlpha\fDemoOmega", "DemoAlphaDemoOmega ", "\tDemoAlphaDemoOmega"])
def test_invalid_key_is_rejected_before_transport(tmp_path, monkeypatch, capsys, key):
    monkeypatch.delenv("OCTOPUS_KB_MODEL_POLICY", raising=False)
    monkeypatch.setenv("BAD_KEY", key)
    vault, raw = _seed_vault(tmp_path, base_url="http://localhost:11434/v1")
    with (vault / ".octopus-kb/config.toml").open("a") as config:
        config.write('api_key_env = "BAD_KEY"\n')
    post = Mock(side_effect=httpx.LocalProtocolError(r"illegal header DemoAlpha\x0cDemoOmega"))
    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(llm, "_sleep", lambda _: None)
    assert cli.main(["propose", str(raw), "--vault", str(vault)]) == 1
    err = capsys.readouterr().err
    assert post.call_count == 0, err
    assert len(err.splitlines()) == 1 and "header or API key contains a character that is not allowed" in err
    assert "DemoAlpha" not in err and "DemoOmega" not in err
    _assert_no_secret_in_control_dir(vault, ["DemoAlpha", "DemoOmega"])


def test_header_validation_matches_http_tokens_and_ascii_field_values():
    llm._validate_request_headers({"X-Custom": "one\ttwo", "Empty": ""})
    for char in [chr(i) for i in range(32) if i != 9] + ["\x7f"]:
        with pytest.raises(LLMError, match="not allowed"):
            llm._validate_request_headers({"X": "a" + char + "b"})
    for name in ["", "Bad Header", "Bad:Header", "Bad\tHeader", "Bad\x7fHeader"]:
        with pytest.raises(LLMError, match="not allowed"):
            llm._validate_request_headers({name: "ok"})
    for value in [" leading", "trailing ", "\tleading", "trailing\t"]:
        with pytest.raises(LLMError, match="not allowed"):
            llm._validate_request_headers({"X": value})


def test_local_protocol_error_never_echoes_details_or_retries(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("OCTOPUS_KB_MODEL_POLICY", raising=False)
    vault, raw = _seed_vault(tmp_path, base_url="http://localhost:11434/v1")
    send = Mock(side_effect=httpx.LocalProtocolError("PrivateDetails\nBanned"))
    monkeypatch.setattr(llm, "_default_transport", lambda: send)
    monkeypatch.setattr(llm, "_sleep", lambda _: None)
    assert cli.main(["propose", str(raw), "--vault", str(vault)]) == 1
    err = capsys.readouterr().err
    assert send.call_count == 1, err
    assert len(err.splitlines()) == 1 and "PrivateDetails" not in err and "Banned" not in err


@pytest.mark.parametrize("host,trust_env", [
    ("127.1", False), ("2130706433", False), ("0x7f000001", False), ("0177.1", False),
    ("127.99.0.3", False), ("0.0.0.0", False), ("0", False), ("[::]", False), ("[::1]", False),
    ("[0:0:0:0:0:0:0:0]", False), ("[::ffff:127.0.0.1]", False),
    ("localhost。", False), ("lab。LOCALHOST｡", False), ("LOCALHOST．", False),
    ("LOCALHOST.", False), ("lab.localhost.", False),
    ("example.invalid", True), ("localhost.example", True), ("127.example", True),
    ("0x80000001", True), ("[2001:db8::1]", True),
])
def test_proxy_selection_without_dns(monkeypatch, host, trust_env):
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:8080")
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a: pytest.fail("unexpected DNS lookup"))
    post = Mock(return_value=httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]}))
    monkeypatch.setattr(httpx, "post", post)
    ChatClient(f"http://{host}/v1").chat(ChatRequest(messages=[]))
    assert post.call_args.kwargs["trust_env"] is trust_env


@pytest.mark.parametrize("host,bypass", [
    ("::1", True), ("::ffff:127.0.0.1", True), ("::ffff:7f00:1", True),
    ("::ffff:0.0.0.0", True), ("::ffff:192.0.2.1", False),
])
def test_ipv6_proxy_bypass_without_ipaddress_loopback(monkeypatch, host, bypass):
    monkeypatch.setattr(llm, "_is_loopback_endpoint", lambda _: False)
    assert llm._bypass_env_proxy(f"http://[{host}]/v1") is bypass


@pytest.mark.parametrize("proxy", [None, "http://proxy.invalid:8080"])
def test_missing_certifi_is_not_a_proxy_failure(monkeypatch, proxy):
    _clear_proxy_env(monkeypatch)
    if proxy:
        monkeypatch.setenv("HTTPS_PROXY", proxy)
    real_import = builtins.__import__

    def block_certifi(name, *args, **kwargs):
        if name == "certifi":
            raise ImportError("No module named 'certifi'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", block_certifi)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda *a: pytest.fail("unexpected send"))
    with pytest.raises(LLMError) as caught:
        ChatClient("https://example.invalid/v1").chat(ChatRequest(messages=[]))
    assert "proxy" not in str(caught.value).lower()
    assert "api key" not in str(caught.value).lower()


def test_malformed_ipv6_base_url_is_a_single_line_cli_error(tmp_path, monkeypatch, capsys):
    url = "http://[::1/v1"
    vault, raw = _seed_vault(tmp_path, base_url=url, model="m")
    monkeypatch.setenv("OCTOPUS_KB_MODEL_POLICY", json.dumps({
        "endpoints": [{"base_url": url, "model": "m", "accounting": _ACCOUNTING}],
    }))
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: pytest.fail("unexpected send"))
    assert cli.main(["propose", str(raw), "--vault", str(vault)]) in (1, 2)
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1 and "Traceback" not in err


_PROXY_PASSWORD = "Demo%2BKey89"
_DECODED_PASSWORD = "Demo+Key89"
_PROXY_URL = f"socks5://alice:{_PROXY_PASSWORD}@127.0.0.1:1080"


def test_direct_loopback_chat_does_not_bind_unused_proxy_password(monkeypatch):
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://bob:password@proxy:3128")
    send = Mock(return_value=(200, {"choices": [{"message": {"content": "reset password"}}]}))
    client = ChatClient("http://localhost:11434/v1", transport=send)
    messages = [{"role": "user", "content": "password reset"}]
    assert client.chat(ChatRequest(messages=messages)).content == "reset password"
    assert send.call_args.args[3]["messages"] == messages


@pytest.mark.parametrize("name", ["HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"])
def test_proxy_password_masked_in_direct_chat_errors_and_http_logs(monkeypatch, caplog, name):
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv(name, _PROXY_URL)
    text = f"{_PROXY_PASSWORD} and {_DECODED_PASSWORD}"

    def send(method, url, headers, body, timeout):
        logging.getLogger("httpcore.proxy").warning("echo %s", text)
        assert body["messages"][0]["content"] == "[REDACTED_SECRET] and [REDACTED_SECRET]"
        return 400, {"error": {"message": text}}

    client = ChatClient("http://example.invalid/v1", transport=send)
    with pytest.raises(LLMError) as caught:
        client.chat(ChatRequest(messages=[{"role": "user", "content": text}]))
    assert "echo" in caplog.text
    for secret in (_PROXY_PASSWORD, _DECODED_PASSWORD):
        assert secret not in caplog.text + str(caught.value)


@pytest.mark.parametrize("echo", [False, True])
def test_proxy_password_masked_before_identity_and_refused_in_proposals(tmp_path, monkeypatch, echo):
    _clear_proxy_env(monkeypatch)
    url = "https://example.invalid/v1"
    monkeypatch.setenv("OCTOPUS_KB_MODEL_POLICY", json.dumps({
        "endpoints": [{"base_url": url, "model": "m", "accounting": _ACCOUNTING}],
    }))
    monkeypatch.setenv("ALL_PROXY", _PROXY_URL)
    monkeypatch.setenv("http_proxy", "http://alice:article@proxy.invalid:8080")
    vault, raw = _seed_vault(tmp_path, base_url=url, model="m")
    raw.write_text(f"article {_PROXY_URL} {_DECODED_PASSWORD}\n", encoding="utf-8")
    entry = _PROXY_URL if echo else "article"
    reply = json.dumps({"operations": [{
        "op": "append_log", "path": "wiki/LOG.md", "entry": entry, "rationale": "test", "confidence": 1.0,
    }]})
    send = Mock(return_value=(200, {"choices": [{"message": {"content": reply}}]}))
    monkeypatch.setattr(llm, "_default_transport", lambda: send)
    if echo:
        with pytest.raises(ProposeRuntimeError, match="model_output_contains_credential"):
            propose_from_raw(raw, vault)
        assert not list((vault / ".octopus-kb/proposals").glob("*.json"))
        assert not list((vault / ".octopus-kb/interpretations/records").glob("*.json"))
    else:
        result = propose_from_raw(raw, vault)
        messages = send.call_args.args[3]["messages"]
        assert "article socks5://alice:[REDACTED_SECRET]@127.0.0.1:1080 [REDACTED_SECRET]" in messages[0]["content"]
        records = (vault / ".octopus-kb/interpretations/records").glob("*.json")
        rows = [json.loads(path.read_text()) for path in records]
        winner = next(row for row in rows if row["accepted"])
        assert winner["request_digest"] == request_digest(messages, {"type": "json_object"})
        assert propose_from_raw(raw, vault).proposal_id == result.proposal_id
    assert send.call_count == 1
    _assert_no_secret_in_control_dir(vault, [_PROXY_PASSWORD, _DECODED_PASSWORD])


@pytest.mark.parametrize("kind", ["json", "text", "connect"])
def test_407_has_fixed_diagnostic_and_one_attempt(monkeypatch, kind):
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("ALL_PROXY", _PROXY_URL)
    echo = f"Details alice:{_DECODED_PASSWORD}@127.0.0.1:1080"
    if kind == "connect":
        post = Mock(side_effect=httpx.ProxyError("407 " + echo))
    elif kind == "json":
        post = Mock(return_value=httpx.Response(407, json={"error": {"message": echo}}))
    else:
        post = Mock(return_value=httpx.Response(407, text=echo))
    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(llm, "_sleep", lambda _: None)
    with pytest.raises(LLMError) as caught:
        ChatClient("https://example.invalid/v1", max_retries=2).chat(ChatRequest(messages=[]))
    assert post.call_count == 1
    assert caught.value.status_code == 407
    assert str(caught.value) == "LLM proxy authentication failed, check the proxy variables"


def _proxy_error_vault(tmp_path, monkeypatch, name):
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv(name, _PROXY_URL)
    url = "https://example.invalid/v1"
    monkeypatch.setenv("OCTOPUS_KB_MODEL_POLICY", json.dumps({
        "endpoints": [{"base_url": url, "model": "m", "accounting": _ACCOUNTING}],
        "budget": {"calls": 1, "input_tokens": 50000, "output_tokens": 8000, "images": 0},
    }))
    return _seed_vault(tmp_path, base_url=url, model="m")


def test_mixed_case_proxy_password_not_stored_or_printed_on_502(tmp_path, monkeypatch, capsys):
    vault, raw = _proxy_error_vault(tmp_path, monkeypatch, "Https_Proxy")
    response = httpx.Response(502, text="unavailable", headers={"Content-Type": f"text/{_DECODED_PASSWORD}"})
    post = Mock(return_value=response)
    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(llm, "_sleep", lambda _: None)
    assert cli.main(["propose", str(raw), "--vault", str(vault)]) == 1
    captured = capsys.readouterr()
    assert post.call_count == 1
    for secret in (_PROXY_PASSWORD, _DECODED_PASSWORD):
        assert secret not in captured.out + captured.err
    record, = (vault / ".octopus-kb/deferred").glob("*.json")
    assert json.loads(record.read_text())["upstream"]["content_type"] == "text/[REDACTED_SECRET]"
    _assert_no_secret_in_control_dir(vault, [_PROXY_PASSWORD, _DECODED_PASSWORD])


@pytest.mark.parametrize("body", [b"unavailable", b'{"error":"unavailable"}', None])
def test_proxy_password_not_persisted_in_deferred_content_type(tmp_path, monkeypatch, body):
    vault, raw = _proxy_error_vault(tmp_path, monkeypatch, "ALL_PROXY")
    content_type = f"text/{_DECODED_PASSWORD}"
    if body is None:
        send = Mock(side_effect=LLMNetworkError("upstream", status_code=502, content_type=content_type))
        monkeypatch.setattr(llm, "_default_transport", lambda: send)
    else:
        send = Mock(return_value=httpx.Response(502, content=body, headers={"content-type": content_type}))
        monkeypatch.setattr(httpx, "post", send)
    monkeypatch.setattr(llm, "_sleep", lambda _: None)
    with pytest.raises(ProposeDeferred) as caught:
        propose_from_raw(raw, vault)
    assert send.call_count == 1
    record = json.loads((vault / caught.value.path).read_text())
    assert record["upstream"]["content_type"] == "text/[REDACTED_SECRET]"
    _assert_no_secret_in_control_dir(vault, [_PROXY_PASSWORD, _DECODED_PASSWORD])


def test_proxy_diagnostics_mask_userinfo_after_any_scheme(monkeypatch):
    _clear_proxy_env(monkeypatch)
    prefix = "a" * 8000
    assert llm._scrub_proxy_credentials(prefix + " socks5://bob:pwd@host") == prefix + " socks5://<redacted>@host"


@pytest.mark.parametrize("prefix", ["http://", "//", ""])
def test_mask_proxy_password_before_stripping_content_type_parameters(monkeypatch, prefix):
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTP_PROXY", prefix + "alice:DemoAlpha%3BDemoOmega@proxy.invalid")
    response = httpx.Response(400, text="bad", headers={"content-type": "text/DemoAlpha;DemoOmega; charset=utf-8"})
    monkeypatch.setattr(httpx, "post", Mock(return_value=response))
    with pytest.raises(LLMError) as caught:
        ChatClient("http://example.invalid/v1").chat(ChatRequest(messages=[]))
    assert caught.value.content_type == "text/[REDACTED_SECRET]"
    assert "DemoAlpha" not in str(caught.value)
