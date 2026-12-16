from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

import httpx
from pydantic import BaseModel

from octopus_kb_compound import __version__


_sleep = time.sleep


class ChatRequest(BaseModel):
    messages: list[dict]
    json_object: bool = False
    temperature: float = 0.1
    max_tokens: int = 2000


class ChatResponse(BaseModel):
    content: str
    model: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    finish_reason: str | None = None


class LLMError(RuntimeError):
    """Base class for LLM client failures."""


class LLMNetworkError(LLMError):
    """Network or retryable upstream failure."""


class LLMAuthError(LLMError):
    """Authentication or authorization failure."""


class LLMRateLimitError(LLMError):
    """Rate limit remained after retries."""


class LLMInvalidOutputError(LLMError):
    """JSON mode was requested but the model response was not JSON."""


class _NonJsonBody:
    """Marker returned by transport when an HTTP response body is not a JSON object."""

    def __init__(self, text: str) -> None:
        self.text = text


Transport = Callable[[str, str, dict[str, str], dict[str, Any], int], tuple[int, Any]]


def _default_transport() -> Transport:
    def _call(method: str, url: str, headers: dict[str, str], json_body: dict[str, Any], timeout: int) -> tuple[int, Any]:
        if method.upper() != "POST":
            raise ValueError(f"Unsupported method: {method}")
        response = httpx.post(url, headers=headers, json=json_body, timeout=timeout)
        try:
            payload = response.json()
        except ValueError:
            return response.status_code, _NonJsonBody(response.text)
        if not isinstance(payload, dict):
            return response.status_code, _NonJsonBody(response.text)
        return response.status_code, payload

    return _call


class ChatClient:
    def __init__(
        self,
        base_url: str,
        api_key: str | None = None,
        default_model: str = "qwen2.5:7b-instruct",
        timeout: int = 60,
        max_retries: int = 2,
        transport: Transport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.default_model = default_model
        self.timeout = timeout
        self.max_retries = max_retries
        self._transport = transport or _default_transport()

    def chat(self, req: ChatRequest, *, retries: int | None = None) -> ChatResponse:
        body: dict[str, Any] = {
            "model": self.default_model,
            "messages": req.messages,
            "temperature": req.temperature,
            "max_tokens": req.max_tokens,
        }
        if req.json_object:
            body["response_format"] = {"type": "json_object"}

        headers = {
            "Content-Type": "application/json",
            "User-Agent": f"octopus-kb/{__version__}",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        response = self._send_with_retries(
            "POST",
            f"{self.base_url}/chat/completions",
            headers,
            body,
            self.max_retries if retries is None else retries,
        )
        parsed = _parse_response(response, self.default_model)
        if req.json_object:
            try:
                json.loads(parsed.content)
            except json.JSONDecodeError as exc:
                raise LLMInvalidOutputError("Model response was not valid JSON") from exc
        return parsed

    def _send_with_retries(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: dict[str, Any],
        max_retries: int,
    ) -> dict:
        last_error: Exception | None = None
        attempts = max_retries + 1
        for attempt in range(attempts):
            try:
                status, response_json = self._transport(method, url, headers, body, self.timeout)
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt == attempts - 1:
                    raise LLMNetworkError(str(exc)) from exc
                _sleep(_retry_delay(attempt))
                continue
            except json.JSONDecodeError as exc:
                raise LLMError(f"LLM returned non-JSON response: {exc}") from exc

            if isinstance(response_json, _NonJsonBody) or not isinstance(response_json, dict):
                raw_text = response_json.text if isinstance(response_json, _NonJsonBody) else str(response_json)
                snippet = " ".join(raw_text.split())[:200]
                msg = f"LLM HTTP {status} returned non-JSON response"
                if snippet:
                    msg = f"{msg}: {snippet}"
                if status >= 500:
                    if attempt == attempts - 1:
                        raise LLMNetworkError(msg)
                    _sleep(_retry_delay(attempt))
                    continue
                raise LLMError(msg)

            if status in (401, 403):
                raise LLMAuthError(_error_message(response_json, status))
            if status == 429:
                if attempt == attempts - 1:
                    raise LLMRateLimitError(_error_message(response_json, status))
                _sleep(_retry_delay(attempt))
                continue
            if status >= 500:
                if attempt == attempts - 1:
                    raise LLMNetworkError(_error_message(response_json, status))
                _sleep(_retry_delay(attempt))
                continue
            if status >= 400:
                raise LLMError(_error_message(response_json, status))
            return response_json

        raise LLMNetworkError(str(last_error) if last_error else "LLM request failed")


def _parse_response(data: dict, default_model: str) -> ChatResponse:
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise LLMError("LLM returned empty response (missing choices)")
    choice = choices[0]
    message = choice.get("message")
    if not isinstance(message, dict):
        raise LLMError("LLM returned empty response (missing message)")
    raw_content = message.get("content")
    if raw_content is None:
        raise LLMError("LLM returned empty response (content is null)")
    if not isinstance(raw_content, str):
        raise LLMError(f"LLM returned non-string content ({type(raw_content).__name__})")
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    return ChatResponse(
        content=raw_content,
        model=str(data.get("model") or default_model),
        input_tokens=usage.get("prompt_tokens"),
        output_tokens=usage.get("completion_tokens"),
        finish_reason=choice.get("finish_reason"),
    )


def _error_message(response_json: dict, status: int) -> str:
    error = response_json.get("error")
    if isinstance(error, dict):
        return str(error.get("message") or error)
    if error:
        return str(error)
    return f"LLM request failed with HTTP {status}"


def _retry_delay(attempt: int) -> float:
    return min(0.25 * (2**attempt), 2.0)
