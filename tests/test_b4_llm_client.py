"""B4 regression tests: LLM client non-JSON/HTML responses and content: null (A-llm)."""

from __future__ import annotations

import json

import httpx
import pytest

import octopus_kb_compound.llm as llm_mod
from octopus_kb_compound.llm import (
    ChatClient,
    ChatRequest,
    LLMError,
    LLMNetworkError,
)
from octopus_kb_compound.propose import ProposeRuntimeError, propose_from_raw
from tests.test_phase1c_controls import _proposal, _vault


def _httpx_response(status: int, text: str, content_type: str = "text/html") -> httpx.Response:
    return httpx.Response(
        status_code=status,
        content=text.encode("utf-8"),
        headers={"content-type": content_type},
        request=httpx.Request("POST", "http://localhost:11434/v1/chat/completions"),
    )


def test_5xx_html_body_via_default_transport_retries_and_raises_retryable_llm_error(monkeypatch):
    monkeypatch.setattr(llm_mod, "_sleep", lambda s: None)
    calls = {"n": 0}

    def fake_post(url, headers, json, timeout, trust_env=True):
        calls["n"] += 1
        return _httpx_response(502, "<html><body>502 Bad Gateway</body></html>")

    monkeypatch.setattr(httpx, "post", fake_post)
    client = ChatClient(base_url="http://localhost:11434/v1", default_model="m", max_retries=2)

    with pytest.raises(LLMNetworkError) as caught:
        client.chat(ChatRequest(messages=[{"role": "user", "content": "hi"}]))

    assert isinstance(caught.value, LLMError)
    assert calls["n"] == 3
    assert "502" in str(caught.value)


def test_5xx_html_body_retries_then_succeeds(monkeypatch):
    monkeypatch.setattr(llm_mod, "_sleep", lambda s: None)
    calls = {"n": 0}

    def fake_post(url, headers, json, timeout, trust_env=True):
        calls["n"] += 1
        if calls["n"] == 1:
            return _httpx_response(503, "<html>Service Temporarily Unavailable</html>")
        return httpx.Response(
            status_code=200,
            json={"choices": [{"message": {"content": "ok"}}], "model": "m", "usage": {}},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    client = ChatClient(base_url="http://localhost:11434/v1", default_model="m", max_retries=2)

    resp = client.chat(ChatRequest(messages=[{"role": "user", "content": "hi"}]))
    assert resp.content == "ok"
    assert calls["n"] == 2


@pytest.mark.parametrize(
    "status,body",
    [
        (200, "<html><body>Login required</body></html>"),
        (400, "Bad Request: malformed body"),
        (404, "Not Found"),
        (429, "Rate limit exceeded (plain text)"),
    ],
)
def test_non_5xx_non_json_body_raises_non_retryable_llm_error(monkeypatch, status, body):
    monkeypatch.setattr(llm_mod, "_sleep", lambda s: None)
    calls = {"n": 0}

    def fake_post(url, headers, json, timeout, trust_env=True):
        calls["n"] += 1
        return _httpx_response(status, body)

    monkeypatch.setattr(httpx, "post", fake_post)
    client = ChatClient(base_url="http://localhost:11434/v1", default_model="m", max_retries=2)

    with pytest.raises(LLMError) as caught:
        client.chat(ChatRequest(messages=[{"role": "user", "content": "hi"}]))

    assert not isinstance(caught.value, LLMNetworkError)
    assert calls["n"] == 1, "non-5xx non-JSON body must not be retried"
    assert str(status) in str(caught.value)


def test_custom_transport_raising_json_decode_error_is_wrapped_as_llm_error(monkeypatch):
    def broken_transport(method, url, headers, body, timeout):
        raise json.JSONDecodeError("Expecting value", "<html>", 0)

    client = ChatClient(base_url="http://x/v1", default_model="m", max_retries=2, transport=broken_transport)
    with pytest.raises(LLMError) as caught:
        client.chat(ChatRequest(messages=[{"role": "user", "content": "hi"}]))
    assert not isinstance(caught.value, LLMNetworkError)


def test_content_null_raises_empty_response_llm_error_never_none_string():
    def null_transport(method, url, headers, body, timeout):
        return 200, {
            "choices": [{"message": {"role": "assistant", "content": None}, "finish_reason": "tool_calls"}],
            "model": "m",
            "usage": {},
        }

    client = ChatClient(base_url="http://x/v1", default_model="m", transport=null_transport)
    for json_mode in (False, True):
        with pytest.raises(LLMError) as caught:
            client.chat(ChatRequest(messages=[{"role": "user", "content": "hi"}], json_object=json_mode))
        msg = str(caught.value).lower()
        assert "empty" in msg or "null" in msg
        assert str(caught.value) != "None"


def test_propose_retries_on_5xx_html_and_fails_cleanly_on_200_html(tmp_path, monkeypatch):
    monkeypatch.delenv("OCTOPUS_KB_MODEL_POLICY", raising=False)
    monkeypatch.delenv("OCTOPUS_KB_CONFIG", raising=False)
    monkeypatch.setattr(llm_mod, "_sleep", lambda s: None)

    vault, raw = _vault(tmp_path)
    calls = {"n": 0}
    valid_payload = json.loads(_proposal("b4-retry").decode("utf-8"))

    def flaky_post(url, headers, json, timeout, trust_env=True):
        calls["n"] += 1
        if calls["n"] == 1:
            return _httpx_response(502, "<html>502 Bad Gateway</html>")
        return httpx.Response(
            status_code=200,
            json=valid_payload,
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx, "post", flaky_post)
    res = propose_from_raw(raw, vault)
    assert (vault / res.path).is_file()
    assert calls["n"] == 2

    # Non-5xx HTML is wrapped cleanly as ProposeRuntimeError without retry
    raw.write_text("different source for 200 html\n", encoding="utf-8")
    calls_200 = {"n": 0}

    def html_200(url, headers, json, timeout, trust_env=True):
        calls_200["n"] += 1
        return _httpx_response(200, "<html>unexpected proxy page</html>")

    monkeypatch.setattr(httpx, "post", html_200)
    with pytest.raises(ProposeRuntimeError, match="200"):
        propose_from_raw(raw, vault)
    assert calls_200["n"] == 1
