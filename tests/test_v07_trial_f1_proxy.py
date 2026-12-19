"""Trial F1 RED-first tests: loopback bypasses env proxies, non-loopback uses proxy, safe proxy errors."""

from __future__ import annotations

import builtins
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import tomllib
from urllib.parse import urlsplit
import urllib.request

import httpx
import pytest

from octopus_kb_compound import cli, llm
from octopus_kb_compound.llm import ChatClient, ChatRequest, LLMError, LLMNetworkError
from octopus_kb_compound.propose import propose_from_raw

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
    for var in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    ):
        monkeypatch.delenv(var, raising=False)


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
        f'version = 1\n\n[llm]\ndefault_profile = "test"\n\n[llm.profiles.test]\nbase_url = "{base_url}"\nmodel = "{model}"\nmax_retries = 0\n',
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
        monkeypatch.setenv("HTTPS_PROXY", proxy_url)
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

        result = propose_from_raw(raw, vault)
        assert (vault / result.path).is_file()
        assert len(model_hits) == 1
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


@pytest.mark.parametrize(
    "env_var,bad_proxy",
    [
        ("HTTP_PROXY", "not_a_url://alice:SuperSecretProxyPw99@proxy.invalid:8080"),
        ("HTTP_PROXY", "bogus://alice:SuperSecretProxyPw99@proxy.invalid:8080"),
        ("HTTP_PROXY", "http://alice:SuperSecretProxyPw99"),
        ("ALL_PROXY", "http://alice:SuperSecretProxyPw99@proxy.invalid:notaport"),
    ],
)
def test_f1_broken_proxy_url_with_password_gives_one_line_error_without_password(
    tmp_path, monkeypatch, capsys, env_var, bad_proxy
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

    client = ChatClient(base_url=remote_url, default_model="remote-model", max_retries=0)
    with pytest.raises(LLMNetworkError) as caught:
        client.chat(ChatRequest(messages=[{"role": "user", "content": "hi"}]))
    msg = str(caught.value)
    assert "\n" not in msg and "\r" not in msg
    assert "SuperSecretProxyPw99" not in msg
    assert "alice" not in msg

    vault, raw = _seed_vault(tmp_path, base_url=remote_url, model="remote-model")
    rc = cli.main(["propose", str(raw), "--vault", str(vault)])
    captured = capsys.readouterr()
    assert rc == 1
    lines = [line for line in captured.err.splitlines() if line.strip()]
    assert len(lines) == 1, captured.err
    assert "Traceback" not in captured.err
    assert "SuperSecretProxyPw99" not in captured.err
    assert "alice" not in captured.err


def test_f1_missing_socksio_gives_one_line_llm_network_error_and_exit_1(tmp_path, monkeypatch, capsys):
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

    client = ChatClient(base_url=remote_url, default_model="remote-model", max_retries=0)
    with pytest.raises(LLMNetworkError) as caught:
        client.chat(ChatRequest(messages=[{"role": "user", "content": "hi"}]))
    msg = str(caught.value)
    assert "\n" not in msg and "\r" not in msg
    assert "SocksSecretPw88" not in msg
    assert "alice" not in msg

    vault, raw = _seed_vault(tmp_path, base_url=remote_url, model="remote-model")
    rc = cli.main(["propose", str(raw), "--vault", str(vault)])
    captured = capsys.readouterr()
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
