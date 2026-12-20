from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import socket
import sys
import time
import traceback
from collections.abc import Callable, Iterator
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

import httpx
from pydantic import BaseModel, ValidationError

from octopus_kb_compound import __version__
from octopus_kb_compound.controls import (
    INVALID_SERVED_MODEL,
    ActiveSecretLeakError,
    _is_loopback_endpoint,
    active_secrets,
    assert_no_active_secret,
    endpoint_credential_error,
    format_validation_error,
    is_valid_served_model,
    safe_diag,
    sanitize_endpoint,
    sanitize_urls_in_text,
    scrub,
    secret_scope,
)


_sleep = time.sleep


class ChatRequest(BaseModel):
    messages: list[dict]
    json_object: bool = False
    temperature: float | None = 0.1
    max_tokens: int = 2000


class ChatResponse(BaseModel):
    content: str
    model: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    finish_reason: str | None = None


class LLMError(RuntimeError):
    """Base class for LLM client failures."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        content_type: str | None = None,
        body_length: int | None = None,
        body_sha256: str | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
    ) -> None:
        super().__init__(re.sub(r"[\ud800-\udfff]", "\ufffd", message))
        self.status_code = status_code
        self.content_type = content_type
        self.body_length = body_length
        self.body_sha256 = body_sha256
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens

    def persisted_meta(self) -> dict[str, Any]:
        meta: dict[str, Any] = {}
        if self.status_code is not None:
            meta["status_code"] = self.status_code
        if self.content_type is not None:
            meta["content_type"] = _extract_content_type(self.content_type)
        if self.body_length is not None:
            meta["byte_length"] = self.body_length
        if self.body_sha256 is not None:
            meta["sha256"] = self.body_sha256
        return meta

    def persisted_summary(self) -> str:
        if self.status_code is not None:
            ct = f" ({_extract_content_type(self.content_type)})" if self.content_type else ""
            parts = [f"HTTP {self.status_code}{ct}"]
            if self.body_length is not None:
                parts.append(f"{self.body_length} bytes")
            if self.body_sha256 is not None:
                parts.append(f"sha256={self.body_sha256}")
            return ", ".join(parts)
        return f"upstream_error ({type(self).__name__})"


class LLMNetworkError(LLMError):
    """Network or retryable upstream failure."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        content_type: str | None = None,
        body_length: int | None = None,
        body_sha256: str | None = None,
        retryable: bool = True,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            content_type=content_type,
            body_length=body_length,
            body_sha256=body_sha256,
        )
        self.retryable = retryable


class LLMAuthError(LLMError):
    """Authentication or authorization failure."""


class LLMRateLimitError(LLMError):
    """Rate limit remained after retries."""


class LLMInvalidOutputError(LLMError):
    """JSON mode was requested but the model response was not JSON."""


class LLMOutputTruncatedError(LLMError):
    """Model response was cut off at max_tokens (finish_reason == 'length')."""

    def __init__(
        self,
        message: str,
        *,
        model: str | None = None,
        max_tokens: int | None = None,
        **meta: Any,
    ) -> None:
        super().__init__(message, **meta)
        self.model = model
        self.max_tokens = max_tokens


class LLMCredentialLeakError(LLMError):
    """Model response contained an active configured credential."""


class _NonJsonBody:
    """Marker returned by transport when an HTTP response body is not a JSON object."""

    def __init__(
        self,
        text: str,
        content_type: str = "",
        raw_bytes: bytes | None = None,
        *,
        body_length: int | None = None,
        body_sha256: str | None = None,
    ) -> None:
        self.text = text
        self.content_type = content_type
        self.raw_bytes = raw_bytes
        self.body_length = body_length
        self.body_sha256 = body_sha256


class _JsonBody:
    """Parsed JSON object paired with wire metadata captured before parsing."""

    def __init__(
        self,
        payload: dict[str, Any],
        *,
        content_type: str = "",
        body_length: int,
        body_sha256: str,
    ) -> None:
        self.payload = payload
        self.content_type = content_type
        self.body_length = body_length
        self.body_sha256 = body_sha256


_HTTP_LOG_NAMES = (
    "httpx",
    "httpcore",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.proxy",
    "httpcore.socks",
)


def _sanitize_log_text(text: str, *, preserve_format: bool) -> str:
    if not text:
        return ""
    if not preserve_format:
        return safe_diag(text, limit=None)
    return scrub(sanitize_urls_in_text(text))


def _sanitize_log_arg(arg: Any) -> Any:
    if arg is None or isinstance(arg, (bool, int, float)):
        return arg
    if isinstance(arg, httpx.URL):
        return scrub(sanitize_endpoint(str(arg)))
    if isinstance(arg, (bytes, bytearray)):
        return safe_diag(arg.decode("utf-8", errors="replace"), limit=200)
    if isinstance(arg, str):
        stripped = arg.strip()
        if stripped.lower().startswith(("http://", "https://")) and not any(ch.isspace() for ch in stripped):
            return scrub(sanitize_endpoint(stripped))
        return safe_diag(arg, limit=200)
    return safe_diag(arg, limit=200)


def _format_exc_info(exc_info: Any) -> str:
    if isinstance(exc_info, BaseException):
        ei = (type(exc_info), exc_info, exc_info.__traceback__)
    elif exc_info is True:
        ei = sys.exc_info()
    elif isinstance(exc_info, tuple) and len(exc_info) == 3:
        ei = exc_info
    else:
        return safe_diag(exc_info, limit=None)
    if ei[0] is None:
        return ""
    return "".join(traceback.format_exception(*ei)).rstrip("\n")


class _HTTPLogFilter(logging.Filter):
    """Rewrite httpx/httpcore log messages, args, and exception fields through the diagnostic boundary."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = _sanitize_log_text(record.msg, preserve_format=bool(record.args))
        elif record.msg is not None:
            record.msg = safe_diag(record.msg, limit=200)
        if isinstance(record.args, tuple):
            record.args = tuple(_sanitize_log_arg(arg) for arg in record.args)
        elif isinstance(record.args, dict):
            record.args = {k: _sanitize_log_arg(v) for k, v in record.args.items()}
        elif record.args is not None:
            record.args = _sanitize_log_arg(record.args)
        if record.exc_text:
            record.exc_text = safe_diag(record.exc_text, limit=None)
        if record.exc_info:
            if not record.exc_text:
                formatted_exc = _format_exc_info(record.exc_info)
                record.exc_text = safe_diag(formatted_exc, limit=None) if formatted_exc else None
            record.exc_info = None
        if record.stack_info:
            record.stack_info = safe_diag(record.stack_info, limit=None)
        return True


_HTTP_LOG_FILTER = _HTTPLogFilter()


def _install_http_log_filter() -> None:
    """Idempotently attach the diagnostic filter to httpx/httpcore loggers without changing log levels."""
    for name in _HTTP_LOG_NAMES:
        logger = logging.getLogger(name)
        if _HTTP_LOG_FILTER not in logger.filters:
            logger.addFilter(_HTTP_LOG_FILTER)


def _completion_url(base_url: str) -> str:
    """Append ``/chat/completions`` to the parsed URL path, preserving any query string."""
    try:
        parts = urlsplit(base_url.strip())
    except ValueError:
        raise LLMError("Invalid LLM base_url") from None
    path = f"{parts.path.rstrip('/')}/chat/completions"
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment))


def _extract_content_type(raw: str) -> str:
    # A decoded password can itself contain a semicolon.
    return safe_diag(raw, limit=64).partition(";")[0].strip()


Transport = Callable[[str, str, dict[str, str], dict[str, Any], int], tuple[int, Any]]


_PROXY_ENV_NAMES = {"http_proxy", "https_proxy", "all_proxy"}
_PROXY_AUTH_ERROR = "LLM proxy authentication failed, check the proxy variables"
_INVALID_HEADER = "LLM request header or API key contains a character that is not allowed"
_ANY_SCHEME_USERINFO_RE = re.compile(r"//[^\s'\"<>/@]+@")


def _env_proxy_urls() -> Iterator[str]:
    for name, value in os.environ.items():
        if name.lower() in _PROXY_ENV_NAMES and value:
            yield value


def _proxy_passwords(endpoint: str) -> list[str]:
    """Collect both spellings for secret_scope, which ignores values shorter than eight."""
    if _bypass_env_proxy(endpoint):
        return []
    passwords = []
    for value in _env_proxy_urls():
        if "@" not in value:
            continue
        if "://" not in value and not value.startswith("//"):
            value = "//" + value
        try:
            password = urlsplit(value).password
        except ValueError:
            continue  # Let HTTPX diagnose malformed proxy configuration if used.
        if password:
            passwords.extend((password, unquote(password)))
    return passwords


def _scrub_proxy_credentials(text: str) -> str:
    """Remove proxy URLs and userinfo credentials from diagnostic strings."""
    if not text:
        return ""
    cleaned = text
    for value in _env_proxy_urls():
        if ("://" in value or "@" in value) and value in cleaned:
            cleaned = cleaned.replace(value, "<redacted-proxy>")
    return _ANY_SCHEME_USERINFO_RE.sub("//<redacted>@", cleaned)


def _validate_request_headers(headers: dict[str, str]) -> None:
    """Require HTTP token names and printable ASCII values with only internal SP/HTAB."""
    for name, value in headers.items():
        if (
            not re.fullmatch(r"[-!#$%&'*+.^_`|~0-9A-Za-z]+", name)
            or value != value.strip()
            or not re.fullmatch(r"[\t\x20-\x7e]*", value)
        ):
            raise LLMError(_INVALID_HEADER)


def _bypass_env_proxy(url: str) -> bool:
    """Decide trust_env without resolving names or widening the model policy."""
    normalized = url.translate(str.maketrans("。．｡", "..."))
    if _is_loopback_endpoint(normalized):
        return True
    try:
        host = (urlsplit(normalized).hostname or "").rstrip(".")
        if ":" in host:
            address = socket.inet_pton(socket.AF_INET6, host)
            if not address.startswith(bytes(10) + b"\xff\xff"):
                return address in (bytes(16), bytes(15) + b"\x01")
            address = address[-4:]  # Apply the same IPv4 rule to mapped addresses.
        else:
            address = socket.inet_aton(host)
    except (OSError, ValueError):
        return False
    return address[0] == 127 or address == bytes(4)


def _probe_env_proxy_error(url: str, original_exc: BaseException) -> LLMNetworkError | None:
    """Return a credential-free proxy setup error iff environment proxy setup itself fails."""
    if not any(_env_proxy_urls()):
        return None
    try:
        with httpx.Client(trust_env=True):
            return None
    except (ImportError, httpx.InvalidURL, ValueError) as exc:
        if type(exc) is not type(original_exc) or str(exc) != str(original_exc):
            return None
        if isinstance(exc, ImportError) and "socksio" in str(exc).lower():
            detail = "missing 'socksio' package for SOCKS proxy (install 'httpx[socks]')"
        elif isinstance(exc, httpx.InvalidURL) or "proxy url" in str(exc).lower():
            detail = "invalid proxy URL in environment"
        else:
            return None
    return LLMNetworkError(
        f"LLM proxy setup for {sanitize_endpoint(url)} failed: {detail} (check HTTP_PROXY/HTTPS_PROXY/ALL_PROXY)",
        retryable=False,
    )


def _default_transport() -> Transport:
    def _call(method: str, url: str, headers: dict[str, str], json_body: dict[str, Any], timeout: int) -> tuple[int, Any]:
        if method.upper() != "POST":
            raise ValueError(f"Unsupported method: {method}")
        trust_env = not _bypass_env_proxy(url)
        try:
            response = httpx.post(
                url,
                headers=headers,
                json=json_body,
                timeout=timeout,
                trust_env=trust_env,
            )
        except (ImportError, httpx.InvalidURL, ValueError) as exc:
            if trust_env and not isinstance(exc, UnicodeEncodeError):
                proxy_err = _probe_env_proxy_error(url, exc)
                if proxy_err is not None:
                    raise proxy_err from None
            safe_url = sanitize_endpoint(url)
            raise LLMError(
                f"LLM request to {safe_url} failed ({type(exc).__name__})"
            ) from None
        raw_bytes = response.content
        body_length = len(raw_bytes)
        body_sha256 = hashlib.sha256(raw_bytes).hexdigest()
        content_type = response.headers.get("content-type", "")
        try:
            payload = response.json()
        except ValueError:
            return response.status_code, _NonJsonBody(
                response.text,
                content_type=content_type,
                raw_bytes=raw_bytes,
                body_length=body_length,
                body_sha256=body_sha256,
            )
        if not isinstance(payload, dict):
            return response.status_code, _NonJsonBody(
                response.text,
                content_type=content_type,
                raw_bytes=raw_bytes,
                body_length=body_length,
                body_sha256=body_sha256,
            )
        return response.status_code, _JsonBody(
            payload,
            content_type=content_type,
            body_length=body_length,
            body_sha256=body_sha256,
        )

    return _call


_SENSITIVE_HEADER_TOKENS = ("auth", "key", "token", "secret", "cookie", "pass", "cred")


def _request_secrets(headers: dict[str, str], api_key: str | None, endpoint: str) -> tuple[str, ...]:
    vals = _proxy_passwords(endpoint)
    if api_key:
        vals.append(api_key)
    for name, value in headers.items():
        low = name.lower()
        if any(tok in low for tok in _SENSITIVE_HEADER_TOKENS) and value:
            vals.append(value)
    return tuple(vals)


def _scrub_message_content(value: Any, pattern: re.Pattern[str]) -> Any:
    if isinstance(value, str):
        return pattern.sub("[REDACTED_SECRET]", value)
    if isinstance(value, list):
        return [_scrub_message_content(item, pattern) for item in value]
    if isinstance(value, dict):
        return {k: _scrub_message_content(v, pattern) for k, v in value.items()}
    return value


def _scrub_messages(messages: list[dict], known: tuple[str, ...]) -> list[dict]:
    if not known:
        return [dict(msg) for msg in messages]
    pattern = re.compile("|".join(map(re.escape, known)))
    out: list[dict] = []
    for msg in messages:
        copied = dict(msg)
        if "content" in copied:
            copied["content"] = _scrub_message_content(copied["content"], pattern)
        out.append(copied)
    return out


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
        cred_err = endpoint_credential_error(base_url)
        if cred_err is not None:
            raise ValueError(f"LLM base_url {cred_err}")
        if isinstance(default_model, str) and default_model.strip() == INVALID_SERVED_MODEL:
            raise ValueError("LLM default_model must not be the invalid served model placeholder")
        _install_http_log_filter()
        stripped_url = base_url.strip()
        self.base_url = stripped_url.rstrip("/") if "?" not in stripped_url else stripped_url
        self.api_key = api_key
        self.default_model = default_model
        self.timeout = timeout
        self.max_retries = max_retries
        self._transport = transport or _default_transport()

    def chat(self, req: ChatRequest, *, retries: int | None = None) -> ChatResponse:
        headers = {
            "Content-Type": "application/json",
            "User-Agent": f"octopus-kb/{__version__}",
        }
        if self.api_key:
            if self.api_key[0].isspace():
                raise LLMError(_INVALID_HEADER)
            headers["Authorization"] = f"Bearer {self.api_key}"
        _validate_request_headers(headers)

        with secret_scope(_request_secrets(headers, self.api_key, self.base_url)):
            known = active_secrets()
            body: dict[str, Any] = {
                "model": self.default_model,
                "messages": _scrub_messages(req.messages, known),
            }
            if req.temperature is not None:
                body["temperature"] = req.temperature
            body["max_tokens"] = req.max_tokens
            if req.json_object:
                body["response_format"] = {"type": "json_object"}
            response = self._send_with_retries(
                "POST",
                _completion_url(self.base_url),
                headers,
                body,
                self.max_retries if retries is None else retries,
            )
            parsed = _parse_response(response, self.default_model)
            decoded_json: object = None
            invalid_json = False
            if req.json_object or known:
                try:
                    decoded_json = json.loads(parsed.content)
                except (ValueError, RecursionError):
                    if req.json_object:
                        invalid_json = True
            try:
                assert_no_active_secret(parsed.content, decoded_json)
            except ActiveSecretLeakError:
                raw_bytes = parsed.content.encode("utf-8", errors="backslashreplace")
                raise LLMCredentialLeakError(
                    "model_output_contains_credential: model response contained an active credential",
                    status_code=200,
                    body_length=len(raw_bytes),
                    body_sha256=hashlib.sha256(raw_bytes).hexdigest(),
                ) from None
            if parsed.finish_reason == "length":
                raw_bytes = parsed.content.encode("utf-8", errors="backslashreplace")
                raise LLMOutputTruncatedError(
                    f"LLM response was cut off at max_output_tokens ({req.max_tokens}); "
                    "raise max_output_tokens under [llm.profiles.<name>] in .octopus-kb/config.toml",
                    status_code=200,
                    content_type="application/json",
                    body_length=len(raw_bytes),
                    body_sha256=hashlib.sha256(raw_bytes).hexdigest(),
                    model=parsed.model,
                    max_tokens=req.max_tokens,
                    input_tokens=parsed.input_tokens,
                    output_tokens=parsed.output_tokens,
                ) from None
            if re.search(r"[\ud800-\udfff]", parsed.content):
                raise LLMError("LLM response contained invalid Unicode")
            if invalid_json:
                raw_bytes = parsed.content.encode("utf-8")
                raise LLMInvalidOutputError(
                    "Model response was not valid JSON",
                    status_code=200,
                    content_type="application/json",
                    body_length=len(raw_bytes),
                    body_sha256=hashlib.sha256(raw_bytes).hexdigest(),
                    input_tokens=parsed.input_tokens,
                    output_tokens=parsed.output_tokens,
                ) from None
            return parsed

    def _send_with_retries(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: dict[str, Any],
        max_retries: int,
    ) -> dict:
        last_error: LLMError | None = None
        attempts = max_retries + 1
        for attempt in range(attempts):
            try:
                status, response_json = self._transport(method, url, headers, body, self.timeout)
            except httpx.LocalProtocolError:
                raise LLMError("LLM request failed (local HTTP protocol error)") from None
            except httpx.HTTPError as exc:
                if isinstance(exc, httpx.ProxyError) and str(exc).partition(" ")[0] == "407":
                    raise LLMAuthError(_PROXY_AUTH_ERROR, status_code=407) from None
                safe_url = sanitize_endpoint(url)
                detail = " ".join(_scrub_proxy_credentials(safe_diag(exc, limit=None)).split())[:200]
                err_msg = f"LLM request to {safe_url} failed ({type(exc).__name__})"
                if detail:
                    err_msg = f"{err_msg}: {detail}"
                last_error = LLMNetworkError(err_msg)
                if attempt == attempts - 1:
                    raise last_error from None
                _sleep(_retry_delay(attempt))
                continue
            except json.JSONDecodeError as exc:
                detail = safe_diag(exc, limit=200)
                raise LLMError(f"LLM returned non-JSON response: {detail}") from None

            if status == 407:
                raise LLMAuthError(_PROXY_AUTH_ERROR, status_code=407)
            raw_meta: dict[str, Any] | None = None
            if isinstance(response_json, _JsonBody):
                raw_meta = {
                    "status_code": status,
                    "content_type": _extract_content_type(response_json.content_type) or "application/json",
                    "body_length": response_json.body_length,
                    "body_sha256": response_json.body_sha256,
                }
                response_json = response_json.payload

            if isinstance(response_json, _NonJsonBody) or not isinstance(response_json, dict):
                raw_text = response_json.text if isinstance(response_json, _NonJsonBody) else str(response_json)
                if (
                    isinstance(response_json, _NonJsonBody)
                    and response_json.body_length is not None
                    and response_json.body_sha256 is not None
                ):
                    body_length = response_json.body_length
                    body_sha256 = response_json.body_sha256
                else:
                    raw_bytes = (
                        response_json.raw_bytes
                        if isinstance(response_json, _NonJsonBody) and response_json.raw_bytes is not None
                        else raw_text.encode("utf-8", errors="backslashreplace")
                    )
                    body_length = len(raw_bytes)
                    body_sha256 = hashlib.sha256(raw_bytes).hexdigest()
                content_type = _extract_content_type(
                    response_json.content_type if isinstance(response_json, _NonJsonBody) else ""
                )
                meta = {
                    "status_code": status,
                    "content_type": content_type or "application/octet-stream",
                    "body_length": body_length,
                    "body_sha256": body_sha256,
                }
                snippet = safe_diag(raw_text, limit=200)
                ct_part = f" ({content_type})" if content_type else ""
                msg = f"LLM HTTP {status}{ct_part} returned non-JSON response"
                if snippet:
                    msg = f"{msg}: {snippet}"
                if status >= 500:
                    if attempt == attempts - 1:
                        raise LLMNetworkError(msg, **meta)
                    _sleep(_retry_delay(attempt))
                    continue
                raise LLMError(msg, **meta)

            if not 200 <= status < 300:
                if raw_meta is not None:
                    meta = raw_meta
                else:
                    raw_text = json.dumps(response_json, sort_keys=True, ensure_ascii=False)
                    raw_bytes = raw_text.encode("utf-8", errors="backslashreplace")
                    meta = {
                        "status_code": status,
                        "content_type": "application/json",
                        "body_length": len(raw_bytes),
                        "body_sha256": hashlib.sha256(raw_bytes).hexdigest(),
                    }
                msg = _error_message(response_json, status)
                if status in (401, 403):
                    raise LLMAuthError(msg, **meta)
                if status == 429:
                    if attempt == attempts - 1:
                        raise LLMRateLimitError(msg, **meta)
                    _sleep(_retry_delay(attempt))
                    continue
                if status >= 500:
                    if attempt == attempts - 1:
                        raise LLMNetworkError(msg, **meta)
                    _sleep(_retry_delay(attempt))
                    continue
                raise LLMError(msg, **meta)
            return response_json

        raise LLMNetworkError(str(last_error) if last_error else "LLM request failed")


def _usage_count(value: object) -> int | None:
    """Reject booleans, negatives and coercible strings/floats before model validation."""
    return value if type(value) is int and value >= 0 else None


def _parse_response(data: dict, default_model: str) -> ChatResponse:
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise LLMError("LLM returned empty response (missing choices)")
    choice = choices[0]
    message = choice.get("message")
    if not isinstance(message, dict):
        raise LLMError("LLM returned empty response (missing message)")
    raw_content = message.get("content")
    finish_reason = choice.get("finish_reason")
    if raw_content is None:
        if finish_reason == "length":
            raw_content = ""
        else:
            raise LLMError("LLM returned empty response (content is null)")
    if not isinstance(raw_content, str):
        raise LLMError(f"LLM returned non-string content ({type(raw_content).__name__})")
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    if "model" not in data:
        served_model = default_model
    else:
        raw_model = data["model"]
        if is_valid_served_model(raw_model):
            served_model = raw_model
        else:
            raise LLMError(
                f"served_model_invalid: provider returned invalid model identifier ({INVALID_SERVED_MODEL})"
            ) from None
    try:
        return ChatResponse(
            content=raw_content,
            model=served_model,
            input_tokens=_usage_count(usage.get("prompt_tokens")),
            output_tokens=_usage_count(usage.get("completion_tokens")),
            finish_reason=finish_reason,
        )
    except ValidationError as exc:
        raise LLMError(f"LLM returned malformed response metadata: {format_validation_error(exc)}") from None


def _error_message(response_json: dict, status: int) -> str:
    error = response_json.get("error")
    if isinstance(error, dict):
        raw = str(error.get("message") or error)
    elif error:
        raw = str(error)
    else:
        return f"LLM request failed with HTTP {status}"
    sanitized = safe_diag(raw, limit=200)
    return f"LLM HTTP {status}: {sanitized}" if sanitized else f"LLM request failed with HTTP {status}"


def _retry_delay(attempt: int) -> float:
    return min(0.25 * (2**attempt), 2.0)
