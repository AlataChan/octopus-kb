"""Propose controls: policy, interpretation key, replay, and budget.

The rules match the parser's control contract. This module does not import
the parser. ``propose`` sends, including the schema-reminder retry, reserve
budget before the call. Secret patterns are always enforced; PII redaction
defaults to ``observe`` (log only) on loopback endpoints and ``enforce``
(mask) on remote endpoints (D5). An endpoint with no accounting entry fails
closed. ``RunBudget`` is a per-request bound rebuilt on every ``propose``
invocation (bounding prompt/output size and retries within a single request,
not cumulative spend across separate invocations).

``OCTOPUS_KB_MODEL_POLICY`` is optional JSON::

    {"endpoints": [{"base_url", "model", "accounting"}], "budget": {...}}

When it is unset, the local default endpoint and a wide ``kb.propose``
budget are used, so existing single-model CLI usage keeps working.
"""

from __future__ import annotations

import fcntl
import ipaddress
import json
import logging
import math
import os
import re
import tempfile
import uuid
from collections.abc import Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qsl, unquote_plus, urlparse

from octopus_kb_compound.jsoncanon import canonical_json, sha256_canonical

_LOG = logging.getLogger(__name__)

_VALID_TEXT_F4_MODES = frozenset({"observe", "enforce"})

_D, _AN = r"[0-9\uff10-\uff19]", r"A-Za-z0-9\uff10-\uff19"
# Explicit boundaries (never \b / \w, which treat CJK characters as word chars).
_EMAIL_RE = re.compile(
    rf"(?<![{_AN}._%+-])[{_AN}._%+-]+[@\uff20][{_AN}-]+(?:[.\uff0e][{_AN}-]+)*[.\uff0e][A-Za-z]{{2,}}(?![{_AN}-])"
)
_NUMERIC_PII_RES = (
    (re.compile(rf"(?<![{_AN}])(?:{_D}{{15}}|{_D}{{17}}[0-9\uff10-\uff19Xx])(?![{_AN}])"), "[REDACTED_ID]", 2),
    (re.compile(rf"(?<![{_AN}]){_D}{{13,19}}(?![{_AN}])"), "[REDACTED_CARD]", 3),
    (re.compile(rf"(?<![{_AN}])[1\uff11]{_D}{{10}}(?![{_AN}])"), "[REDACTED_PHONE]", 4),
)
_GENERIC_PHONE_RE = re.compile(
    rf"(?<![{_AN}])(?:"
    rf"(?:[+\uff0b]{_D}{{1,3}}[ \t\-\uff0d.\uff0e]?)?[\(\uff08]{_D}{{2,4}}[\)\uff09][ \t\-\uff0d.\uff0e]?{_D}(?:[ \t\-\uff0d.\uff0e]?{_D}){{5,}}"
    rf"|(?:[+\uff0b]{_D}{{1,3}}[ \t\-\uff0d])?{_D}(?:[ \t\-\uff0d]?{_D}){{9,}}"
    rf"|(?<![.\uff0e])(?:[+\uff0b]{_D}{{1,3}}[.\uff0e])?{_D}{{2,4}}[.\uff0e]{_D}{{3,4}}[.\uff0e]{_D}{{4}}(?![.\uff0e]{_D})"
    rf")(?![{_AN}])"
)
_DATE_OR_TIME_RE = re.compile(
    r"(?<![A-Za-z0-9])[0-9]{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])"
    r"(?:[Tt ](?:[01][0-9]|2[0-3]):[0-5][0-9](?::[0-5][0-9](?:\.[0-9]{1,9})?)?(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?)?(?![0-9])"
    r"|(?<![A-Za-z0-9:])(?:[01]?[0-9]|2[0-3]):[0-5][0-9](?::[0-5][0-9](?:\.[0-9]{1,9})?)?(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?(?![0-9])"
)
_PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----")
_PREFIXED_KEY_RES = (
    re.compile(r"(?<![A-Za-z0-9-])(?:sk|rk)-[A-Za-z0-9][A-Za-z0-9_-]{7,}(?![A-Za-z0-9_-])", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9-])(?:ghp_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,})(?![A-Za-z0-9_-])"),
    re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])"),
)
_WRAP = r"[ \t]*\\?[ \t]*\r?\n[ \t]*(?:>[ \t]*)?(?!\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])(?![A-Za-z0-9_]))"
_PREFIXED_KEY_CONT_RE = re.compile(
    rf"{_WRAP}(?!(?:sk|rk)-|ghp_|github_pat_|AKIA)"
    r"(?:(?=[A-Za-z0-9_-]*[0-9_-])[A-Za-z0-9_-]{8,}(?![A-Za-z0-9_-]|[ \t]*[=:])|[A-Za-z]{8,}(?=[`\"'*_.,;:)\]]*(?:\r?\n|$)))",
    re.IGNORECASE,
)
_SPLIT_PREFIX_RE = re.compile(
    rf"(?<![A-Za-z0-9-])(?:sk|rk)-{_WRAP}(?=[A-Za-z0-9_-]*[0-9_-])[A-Za-z0-9_-]{{8,}}(?![A-Za-z0-9_-]|[ \t]*[=:])",
    re.IGNORECASE,
)
_AUTH_HEADER_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:Proxy-)?Authorization[ \t]*:[ \t]*("
    r"(?:Bearer|Basic|Token)(?:[ \t]+[^\r\n\s][^\r\n]*|[ \t]*\r?\n(?:[ \t]+[^\r\n\s][^\r\n]*|[A-Za-z0-9._~+/-]+=*))"
    r"|(?:[ \t]*\r?\n[ \t]+)?[^\r\n\s][^\r\n]*"
    r")",
    re.IGNORECASE,
)
_VAL_PAT = r"(?P<quote>[\"']?)(?P<val>[A-Za-z0-9._~+/=-]*[A-Za-z0-9_~+/=-])(?P=quote)(?![A-Za-z0-9_~+/=-])"
_AUTH_SCHEME_START_RE = re.compile(r"(?<![A-Za-z0-9_-])(?:Bearer|Basic|Token)(?=[ \t]|\\[nrt])", re.IGNORECASE)
_AUTH_SCHEME_RE = re.compile(rf"(?<![A-Za-z0-9_-])(?P<scheme>Bearer|Basic|Token)(?:[ \t]+|\\[nrt]){_VAL_PAT}", re.IGNORECASE)
_API_KEY_HEADER_RE = re.compile(
    rf"(?<![A-Za-z0-9_-])(?:X-)?(?:API-Key|Auth-Token|Access-Token)[ \t]*:[ \t]*(?:[ \t]*\r?\n[ \t]+)?{_VAL_PAT}",
    re.IGNORECASE,
)
_CRED_CHAR_RE = re.compile(r"[0-9._~+/=-]")
_SENSITIVE_QUERY_TOKENS = frozenset(
    {
        "key",
        "apikey",
        "token",
        "secret",
        "sig",
        "signature",
        "auth",
        "authorization",
        "pass",
        "passwd",
        "password",
        "pwd",
        "cred",
        "creds",
        "credential",
        "credentials",
        "session",
        "cookie",
    }
)
# Suffix matching applies only to unambiguous credential suffixes (deliberately
# excluding bare "key" so benign words like "monkey" and "keyword" stay accepted,
# while unseparated names like "accesstoken" or "myapikey" are still rejected).
_SENSITIVE_QUERY_SUFFIXES = ("token", "secret", "password", "passwd", "apikey")
_QUERY_TOKEN_SPLIT_RE = re.compile(r"[_.\-]+")
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_QUERY_PAIR_RE = re.compile(r"(?:^|[?&;])([^=&#;\s]+)=([^&#;\s]+)")
_URL_RE = re.compile(r"https?://(?:\?<redacted>|[^\s\"'<>])+", re.IGNORECASE)
_SERVED_MODEL_RE = re.compile(r"^[A-Za-z0-9._:/@+-]{1,128}$")
INVALID_SERVED_MODEL = "<invalid served model name>"
_MIN_KNOWN_SECRET_LEN = 8
_ACTIVE_SECRETS: ContextVar[tuple[str, ...]] = ContextVar("_ACTIVE_SECRETS", default=())


def _is_sensitive_query_key(name: str) -> bool:
    """Return True if a query parameter name carries a credential token or suffix."""
    segments = [seg for seg in _QUERY_TOKEN_SPLIT_RE.split(name) if seg]
    if not segments:
        return False
    for seg in segments:
        if seg.lower() in _SENSITIVE_QUERY_TOKENS:
            return True
        if any(tok.lower() in _SENSITIVE_QUERY_TOKENS for tok in _CAMEL_BOUNDARY_RE.split(seg) if tok):
            return True
    compacted = "".join(segments).lower()
    return compacted in _SENSITIVE_QUERY_TOKENS or compacted.endswith(_SENSITIVE_QUERY_SUFFIXES)


def _normalize_secrets(values: Iterable[str | None]) -> tuple[str, ...]:
    """Normalize active secrets for exact scrubbing; values shorter than 8 chars are ignored."""
    collected: set[str] = set()
    for raw in values:
        if not isinstance(raw, str):
            continue
        text = raw.strip()
        if len(text) < _MIN_KNOWN_SECRET_LEN:
            continue
        collected.add(text)
        parts = text.split(None, 1)
        if len(parts) == 2 and parts[0].lower() in {"bearer", "basic", "token"}:
            candidate = parts[1].strip()
            if len(candidate) >= _MIN_KNOWN_SECRET_LEN:
                collected.add(candidate)
    return tuple(sorted(collected, key=len, reverse=True))


@contextmanager
def secret_scope(values: Iterable[str | None]):
    """Bind known process/request secrets for ``scrub`` within this scope."""
    token = _ACTIVE_SECRETS.set(_normalize_secrets((*_ACTIVE_SECRETS.get(), *values)))
    try:
        yield
    finally:
        _ACTIVE_SECRETS.reset(token)


def active_secrets() -> tuple[str, ...]:
    """Return normalized active secrets currently bound in ``secret_scope``."""
    return _ACTIVE_SECRETS.get()


def contains_active_secret(value: str, *, extra_secrets: Iterable[str | None] = ()) -> bool:
    """Return True if ``value`` contains any active (or extra) known secret."""
    if not value:
        return False
    known = _normalize_secrets((*_ACTIVE_SECRETS.get(), *extra_secrets))
    return any(secret in value for secret in known)


class ActiveSecretLeakError(ValueError):
    """Model output contained an active configured credential."""


def assert_no_active_secret(
    raw_text: str,
    parsed: object = None,
    *,
    extra_secrets: Iterable[str | None] = (),
) -> None:
    """Raise ``ActiveSecretLeakError`` if ``raw_text`` or any decoded JSON string contains an active secret."""
    known = _normalize_secrets((*_ACTIVE_SECRETS.get(), *extra_secrets))
    if not known:
        return
    if raw_text and any(secret in raw_text for secret in known):
        raise ActiveSecretLeakError("model_output_contains_credential")
    if parsed is None:
        return
    seen: set[int] = set()
    stack: list[object] = [parsed]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if any(secret in item for secret in known):
                raise ActiveSecretLeakError("model_output_contains_credential")
        elif isinstance(item, dict):
            obj_id = id(item)
            if obj_id in seen:
                continue
            seen.add(obj_id)
            for k, v in item.items():
                stack.append(k)
                stack.append(v)
        elif isinstance(item, (list, tuple)):
            obj_id = id(item)
            if obj_id in seen:
                continue
            seen.add(obj_id)
            stack.extend(item)


def scrub(text: str, *, secrets: Iterable[str | None] = ()) -> str:
    """Remove known runtime secrets and R-A secret spans in a single right-to-left pass."""
    raw = str(text or "")
    if not raw:
        return ""
    spans = _merge_spans(_secret_spans(raw, extra_secrets=secrets))
    return _apply_spans(raw, spans) if spans else raw


def is_valid_served_model(value: object) -> bool:
    """Return True only for raw model identifiers matching strict syntax with no secret spans."""
    return (
        isinstance(value, str)
        and value.strip() != INVALID_SERVED_MODEL
        and _SERVED_MODEL_RE.fullmatch(value) is not None
        and scrub(value) == value
    )


def sanitize_served_model(value: object) -> str:
    """Allow only safe provider-reported model identifiers; reject everything else."""
    return value if is_valid_served_model(value) else INVALID_SERVED_MODEL


def endpoint_credential_error(endpoint: str) -> str | None:
    """Return a reason if an endpoint URL carries userinfo or credential query parameters."""
    text = str(endpoint or "").strip()
    if not text:
        return None
    try:
        parsed = urlparse(text)
    except ValueError:
        return None
    if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
        return "must not contain URL userinfo credentials"
    if parsed.query:
        keys = {k for k, _ in parse_qsl(parsed.query, keep_blank_values=True)}
        for seg in re.split(r"[&;]", parsed.query):
            if not seg:
                continue
            raw_key = seg.split("=", 1)[0]
            keys.add(raw_key)
            keys.add(unquote_plus(raw_key))
        if any(_is_sensitive_query_key(k) for k in keys if k):
            return "must not contain credential query parameters"
    return None


def sanitize_endpoint(endpoint: str) -> str:
    """Return ``scheme://host[:port]/path`` without userinfo, with query redacted and path scrubbed."""
    text = str(endpoint or "").strip()
    if not text:
        return ""
    try:
        parsed = urlparse(text)
        port = parsed.port
    except ValueError:
        return "<redacted-endpoint>"
    host = parsed.hostname
    if not parsed.scheme or not host:
        return "<redacted-endpoint>"
    host_display = f"[{host}]" if ":" in host else host
    netloc = f"{host_display}:{port}" if port is not None else host_display
    safe_path = scrub(parsed.path) if parsed.path else ""
    return f"{parsed.scheme}://{netloc}{safe_path}{'?<redacted>' if parsed.query else ''}"


def sanitize_urls_in_text(text: str) -> str:
    """Replace embedded HTTP(S) URLs with their ``sanitize_endpoint`` forms."""
    if not text:
        return ""
    return _URL_RE.sub(
        lambda m: sanitize_endpoint(m.group(0).rstrip("),.;")) + m.group(0)[len(m.group(0).rstrip("),.;")):],
        text,
    )


def format_validation_error(exc: object) -> str:
    """Format a Pydantic-like validation error as field paths and error types only (no input values)."""
    errors_fn = getattr(exc, "errors", None)
    if not callable(errors_fn):
        return safe_diag(exc, limit=200)
    try:
        items = errors_fn(include_input=False, include_url=False)
    except TypeError:
        items = errors_fn()
    parts: list[str] = []
    for err in items:
        if not isinstance(err, dict):
            continue
        loc = err.get("loc") or ()
        path = ".".join(safe_diag(seg, limit=64) for seg in loc) if loc else "<root>"
        err_type = safe_diag(err.get("type") or "validation_error", limit=64)
        parts.append(f"{path}: {err_type}")
    return "; ".join(parts)[:200] if parts else "validation_error"


def safe_diag(value: object, limit: int | None = 200, *, secrets: Iterable[str | None] = ()) -> str:
    """Single diagnostic boundary: sanitize URLs, scrub secrets, redact PII, and bound length."""
    if value is None:
        return ""
    if callable(getattr(value, "errors", None)) and isinstance(value, Exception):
        formatted = format_validation_error(value)
        return formatted[:limit] if limit is not None else formatted
    raw = str(value)
    if not raw:
        return ""
    cleaned = sanitize_urls_in_text(raw)
    extra = tuple(secrets)
    if extra:
        with secret_scope(extra):
            cleaned, _ = scan_text(cleaned, "enforce")
    else:
        cleaned, _ = scan_text(cleaned, "enforce")
    return " ".join(cleaned.split())[:limit] if limit is not None else cleaned


class PolicyError(ValueError):
    """Invalid model policy configuration."""

_DEFAULT_POLICY = {
    "endpoints": [
        {
            "name": "default",
            "base_url": "http://localhost:11434/v1",
            "model": "qwen2.5:7b-instruct",
            "text_f4": "observe",
            "accounting": {
                "byte_bounded": True,
                "per_message_overhead": 8,
                "per_request_overhead": 16,
                "image_cost": 1105,
                "max_image_dimension": 2048,
            },
        }
    ],
    "budget": {
        "family": "kb.propose",
        "calls": 32,
        "input_tokens": 50_000_000,
        "output_tokens": 200_000,
        "images": 8,
        "gpu_seconds": 0,
    },
}


@dataclass
class Decision:
    allowed: bool
    disposition: str
    reason: str | None = None
    hits: int = 0
    texts: tuple[str, ...] = ()
    accounting: dict | None = None


@dataclass
class Reservation:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    images: int = 0


@dataclass
class RunBudget:
    """Per-request resource bound for a single ``propose`` call and its retries.

    ``propose`` creates a fresh ``RunBudget`` via ``load_budget()`` on every
    invocation, so limits constrain individual request size and in-call retries
    rather than persisting across separate CLI or library calls.
    """

    family: str
    limits: dict
    used: Reservation = field(default_factory=Reservation)
    blocked: bool = False
    events: list = field(default_factory=list)

    def reserve(self, item: Reservation) -> str | None:
        """Check each limit on its own. Return the first limit that does not fit."""
        if self.blocked:
            return "blocked"
        pending = {
            "calls": self.used.calls + item.calls,
            "input_tokens": self.used.input_tokens + item.input_tokens,
            "output_tokens": self.used.output_tokens + item.output_tokens,
            "images": self.used.images + item.images,
        }
        for name in ("calls", "input_tokens", "output_tokens", "images"):
            if pending[name] > int(self.limits[name]):
                return name
        self.used = Reservation(
            calls=pending["calls"],
            input_tokens=pending["input_tokens"],
            output_tokens=pending["output_tokens"],
            images=pending["images"],
        )
        return None

    def settle(self, reserved: Reservation, observed: Reservation | None, *, timeout: bool = False) -> dict | None:
        """Missing usage or a timeout keeps the reservation. An overrun is stored unclipped and blocks the run."""
        if observed is None or timeout:
            return None
        input_delta = observed.input_tokens - reserved.input_tokens
        output_delta = observed.output_tokens - reserved.output_tokens
        self.used = Reservation(
            calls=self.used.calls,
            input_tokens=self.used.input_tokens + input_delta,
            output_tokens=self.used.output_tokens + output_delta,
            images=self.used.images,
        )
        if input_delta > 0 or output_delta > 0:
            self.blocked = True
            event = {
                "event": "overrun",
                "input_tokens": observed.input_tokens,
                "output_tokens": observed.output_tokens,
            }
            self.events.append(event)
            return event
        return None


class Policy:
    def __init__(self, document: dict):
        if not isinstance(document, dict):
            raise PolicyError("model policy must be a mapping")
        endpoints_raw = document.get("endpoints")
        if endpoints_raw is not None and not isinstance(endpoints_raw, list):
            raise PolicyError("model policy 'endpoints' must be a list")
        self.document = document
        self.digest = sha256_canonical(document)
        self.endpoints = list(endpoints_raw or [])
        for idx, entry in enumerate(self.endpoints):
            if not isinstance(entry, dict):
                raise PolicyError("model policy endpoint entry must be a mapping")
            if "base_url" in entry and entry["base_url"] is not None:
                cred_err = endpoint_credential_error(str(entry["base_url"]))
                if cred_err is not None:
                    label = str(entry.get("name") or f"endpoints[{idx}]")
                    raise PolicyError(f"model policy endpoint '{label}' base_url {cred_err}")
            raw_model = entry.get("model")
            if isinstance(raw_model, str) and raw_model.strip() == INVALID_SERVED_MODEL:
                label = str(entry.get("name") or f"endpoints[{idx}]")
                raise PolicyError(
                    f"model policy endpoint '{label}' model must not be the invalid served model placeholder"
                )
            if "text_f4" in entry:
                _validate_text_f4_mode(entry["text_f4"])

    def apply(
        self,
        *,
        endpoint: str,
        model: str,
        texts: list[str] | tuple[str, ...],
        endpoint_name: str | None = None,
    ) -> Decision:
        entry = self._entry(endpoint, model, endpoint_name)
        if entry is None:
            return Decision(False, "policy_denied", "endpoint_not_allowlisted")
        accounting = entry.get("accounting")
        if not isinstance(accounting, dict) or not accounting or accounting.get("byte_bounded") is not True:
            return Decision(False, "accounting_unavailable", "accounting_unavailable")
        default_mode = "observe" if _is_loopback_endpoint(endpoint) else "enforce"
        mode = _validate_text_f4_mode(entry["text_f4"]) if "text_f4" in entry else default_mode
        redacted: list[str] = []
        hits = 0
        for text in texts:
            scanned, count = scan_text(text, mode)
            redacted.append(scanned)
            hits += count
        return Decision(True, "allowed", hits=hits, texts=tuple(redacted), accounting=dict(accounting))

    def _entry(self, endpoint: str, model: str, endpoint_name: str | None) -> dict | None:
        if isinstance(model, str) and model.strip() == INVALID_SERVED_MODEL:
            return None
        wanted = endpoint.rstrip("/")
        for entry in self.endpoints:
            if endpoint_name is not None and entry.get("name") != endpoint_name:
                continue
            if str(entry.get("base_url", "")).rstrip("/") == wanted and entry.get("model") == model:
                return entry
        return None


def load_policy() -> Policy:
    raw = os.environ.get("OCTOPUS_KB_MODEL_POLICY")
    if raw is None or not raw.strip():
        return Policy(_DEFAULT_POLICY)
    try:
        document = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PolicyError(f"invalid OCTOPUS_KB_MODEL_POLICY JSON: {safe_diag(exc, limit=200)}") from None
    if not isinstance(document, dict):
        raise PolicyError("model policy must be a mapping")
    return Policy(document)


def load_budget() -> RunBudget:
    """Load a fresh per-request ``RunBudget`` from policy (rebuilt on each propose call)."""
    policy = load_policy()
    raw = policy.document.get("budget") or _DEFAULT_POLICY["budget"]
    limits = {
        "calls": int(raw["calls"]),
        "input_tokens": int(raw["input_tokens"]),
        "output_tokens": int(raw["output_tokens"]),
        "images": int(raw["images"]),
        "gpu_seconds": int(raw.get("gpu_seconds", 0)),
    }
    return RunBudget(family=str(raw.get("family") or "kb.propose"), limits=limits)


def scan_text(value: str, mode: str) -> tuple[str, int]:
    """Count F4 hits and redact in a single right-to-left pass over original spans.

    Secret patterns (and active secrets in ``secret_scope``) are always enforced
    (masked) regardless of ``mode``. PII patterns are merged in one sorted pass
    with secrets when ``mode == "enforce"``, and logged/counted only when
    ``mode == "observe"``. Any other mode raises ``PolicyError``.
    """
    _validate_text_f4_mode(mode)
    raw_secrets = _secret_spans(value)
    raw_pii = _pii_spans(value)
    if mode == "observe":
        secret_spans = _merge_spans(raw_secrets)
        pii_spans = _filter_non_overlapping(_merge_spans(raw_pii), secret_spans)
        if pii_spans:
            _LOG.info("text_f4 observe: detected %d PII match(es); leaving PII unmasked", len(pii_spans))
        return _apply_spans(value, secret_spans), len(secret_spans) + len(pii_spans)
    merged = _merge_spans(raw_secrets + raw_pii)
    return _apply_spans(value, merged), len(merged)


def accounted_input(texts, schema, images, accounting: dict) -> int:
    """UTF-8 content bytes, schema bytes, framing, and image cost. No tokenizer."""
    if accounting.get("byte_bounded") is not True:
        raise ValueError("accounting_unavailable")
    content = sum(len(str(text).encode("utf-8")) for text in texts)
    if schema is not None:
        content += len(canonical_json(schema).encode("utf-8"))
    framing = int(accounting["per_message_overhead"]) * len(texts) + int(accounting["per_request_overhead"])
    image_tokens = sum(_image_tokens(image, accounting) for image in images)
    return content + framing + image_tokens


def request_digest(messages: list[dict], response_format: dict) -> str:
    return sha256_canonical({"messages": messages, "response_format": response_format})


def interpretation_key(
    *,
    tenant: str,
    provenance: str,
    endpoint: str,
    model: str,
    prompt_version_digest: str,
    request_digest_hex: str,
    policy_digest: str,
    source_sha256: str | None = None,
) -> str:
    payload = {
        "tenant": tenant,
        "provenance": provenance,
        "purpose": "propose",
        "endpoint": endpoint.rstrip("/"),
        "model": model,
        "prompt_version_digest": prompt_version_digest,
        "request_digest": request_digest_hex,
        "policy_digest": policy_digest,
    }
    if source_sha256 is not None:
        payload["source_sha256"] = source_sha256
    return sha256_canonical(payload)


class ReplayUnavailable:
    """The index names a record that is no longer on disk."""

    def __init__(self, record_id: str):
        self.record_id = record_id
        self.reason = "replay_unavailable"


class InterpretationStore:
    """Immutable records plus a write-once index of accepted responses."""

    def __init__(self, vault: Path):
        self.root = Path(vault) / ".octopus-kb" / "interpretations"

    def lookup(self, key: str) -> str | ReplayUnavailable | None:
        with _lock(self.root):
            return self._lookup_unlocked(key)

    def publish(
        self,
        key: str,
        response_text: str,
        *,
        provenance: str = "",
        request_digest_hex: str = "",
        attempt: int = 1,
        served_model: str = "",
    ) -> str:
        """Return the winning text. A missing record is replaced and linked."""
        with _lock(self.root):
            current = _read_json(self._index(key))
            regenerated_from = None
            if current and current.get("record_id"):
                existing = self._read_record(str(current["record_id"]))
                if existing is not None and existing.get("accepted") is True:
                    return str(existing.get("response_text") or "")
                regenerated_from = str(current["record_id"])
            record_id = uuid.uuid4().hex
            record = {
                "record_id": record_id,
                "key": key,
                "accepted": True,
                "response_text": response_text,
                "regenerated_from": regenerated_from,
                "provenance": provenance,
                "request_digest": request_digest_hex,
                "attempt": attempt,
                "served_model": served_model,
            }
            directory = self.root / "records"
            directory.mkdir(parents=True, exist_ok=True)
            _write_exclusive(directory / f"{record_id}.json", record)
            index = self._index(key)
            index.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(
                {"record_id": record_id, "regenerated_from": regenerated_from},
                sort_keys=True,
            ) + "\n"
            fd, tmp_name = tempfile.mkstemp(prefix=f".{record_id}.", suffix=".tmp", dir=index.parent)
            tmp_path = Path(tmp_name)
            try:
                _write_all(fd, payload.encode("utf-8"))
                os.fsync(fd)
                os.close(fd)
                fd = -1
                if regenerated_from is not None:
                    os.replace(tmp_path, index)
                else:
                    try:
                        os.link(tmp_path, index)
                    except FileExistsError:
                        winner = self._lookup_unlocked(key)
                        return winner if isinstance(winner, str) else response_text
            finally:
                if fd >= 0:
                    os.close(fd)
                tmp_path.unlink(missing_ok=True)
            return response_text

    def read_winner(self, key: str) -> dict | None:
        with _lock(self.root):
            current = _read_json(self._index(key))
            if not current or not current.get("record_id"):
                return None
            record = self._read_record(str(current["record_id"]))
            if record is None or record.get("accepted") is not True:
                return None
            return record

    def record_attempt(
        self,
        key: str,
        *,
        provenance: str,
        request_digest_hex: str,
        attempt: int,
        served_model: str,
        reason: str,
    ) -> str:
        """Content-free diagnosis for one send. Not a replay winner."""
        record_id = uuid.uuid4().hex
        record = {
            "kind": "attempt",
            "record_id": record_id,
            "key": key,
            "accepted": False,
            "reason": reason,
            "provenance": provenance,
            "request_digest": request_digest_hex,
            "attempt": attempt,
            "served_model": served_model,
        }
        with _lock(self.root):
            directory = self.root / "records"
            directory.mkdir(parents=True, exist_ok=True)
            _write_exclusive(directory / f"{record_id}.json", record)
        return record_id

    def _lookup_unlocked(self, key: str) -> str | ReplayUnavailable | None:
        current = _read_json(self._index(key))
        if not current or not current.get("record_id"):
            return None
        record = self._read_record(str(current["record_id"]))
        if record is None:
            return ReplayUnavailable(str(current["record_id"]))
        if record.get("accepted") is not True:
            return None
        return str(record.get("response_text") or "")

    def _read_record(self, record_id: str) -> dict | None:
        return _read_json(self.root / "records" / f"{record_id}.json")

    def _index(self, key: str) -> Path:
        return self.root / "index" / f"{key}.json"


@contextmanager
def _lock(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    handle = open(root / ".lock", "a+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def _read_json(path: Path) -> dict | None:
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _write_exclusive(path: Path, record: dict) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        _write_all(fd, (json.dumps(record, sort_keys=True) + "\n").encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_all(fd: int, payload: bytes) -> None:
    view = memoryview(payload)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write")
        view = view[written:]


def _is_loopback_endpoint(endpoint: str) -> bool:
    try:
        parsed = urlparse(endpoint.strip())
    except ValueError:
        return False
    host = parsed.hostname
    if not host:
        return False
    host_lower = host.rstrip(".").lower()
    if host_lower == "localhost" or host_lower.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host_lower).is_loopback
    except ValueError:
        return False


def _validate_text_f4_mode(value: object) -> str:
    if isinstance(value, str) and value in _VALID_TEXT_F4_MODES:
        return value
    raise PolicyError("invalid text_f4 redaction mode: expected exact 'observe' or 'enforce'")


_Span = tuple[int, int, str, int]


def _is_credential_like(val: str) -> bool:
    return len(val) >= 8 and bool(val.strip("=")) and _CRED_CHAR_RE.search(val) is not None


def _secret_spans(value: str, *, extra_secrets: Iterable[str | None] = (), include_active: bool = True) -> list[_Span]:
    spans: list[_Span] = []
    known = _normalize_secrets((*(_ACTIVE_SECRETS.get() if include_active else ()), *extra_secrets))
    if known:
        spans.extend((m.start(), m.end(), "[REDACTED_SECRET]", 0) for m in re.finditer("|".join(map(re.escape, known)), value))
    for pat in (_PRIVATE_KEY_RE, _SPLIT_PREFIX_RE):
        spans.extend((m.start(), m.end(), "[REDACTED_SECRET]", 0) for m in pat.finditer(value))
    prefixed_ranges: set[tuple[int, int]] = set()
    for pat in _PREFIXED_KEY_RES:
        for m in pat.finditer(value):
            end = m.end()
            while (cont := _PREFIXED_KEY_CONT_RE.match(value, end)) is not None:
                end = cont.end()
            prefixed_ranges.add((m.start(), end))
            spans.append((m.start(), end, "[REDACTED_SECRET]", 0))
    spans.extend((m.start(1), m.end(1), "[REDACTED_SECRET]", 0) for m in _AUTH_HEADER_RE.finditer(value))
    for start_match in _AUTH_SCHEME_START_RE.finditer(value):
        m = _AUTH_SCHEME_RE.match(value, start_match.start())
        if m is None or not _is_credential_like(m.group("val")):
            continue
        if m.group("scheme").lower() == "token" and not m.group("quote") and (m.start("val"), m.end("val")) in prefixed_ranges:
            continue
        spans.append((m.start(), m.end(), "[REDACTED_SECRET]", 0))
    for m in _API_KEY_HEADER_RE.finditer(value):
        if _is_credential_like(m.group("val")):
            spans.append((m.start("val"), m.end("val"), "[REDACTED_SECRET]", 0))
    for m in _URL_RE.finditer(value):
        raw_url, base = m.group(0), m.start()
        scheme_end = raw_url.find("://") + 3
        auth_end = min((raw_url.find(s, scheme_end) for s in ("/", "?", "#") if raw_url.find(s, scheme_end) != -1), default=len(raw_url))
        at_idx = raw_url.rfind("@", scheme_end, auth_end)
        if at_idx > scheme_end:
            spans.append((base + scheme_end, base + at_idx, "[REDACTED_SECRET]", 0))
        q_idx = raw_url.find("?")
        if q_idx != -1:
            q_end = raw_url.find("#", q_idx)
            q_str = raw_url[q_idx + 1 : (q_end if q_end != -1 else len(raw_url))]
            spans.extend(
                (base + q_idx + 1 + qm.start(2), base + q_idx + 1 + qm.end(2), "[REDACTED_SECRET]", 0)
                for qm in _QUERY_PAIR_RE.finditer(q_str)
                if _is_sensitive_query_key(qm.group(1))
            )
    return spans


def _pii_spans(value: str) -> list[_Span]:
    spans: list[_Span] = [(m.start(), m.end(), "[REDACTED_EMAIL]", 1) for m in _EMAIL_RE.finditer(value)]
    cursor = 0
    segments: list[tuple[int, int]] = []
    for m in _DATE_OR_TIME_RE.finditer(value):
        if m.start() > cursor:
            segments.append((cursor, m.start()))
        cursor = max(cursor, m.end())
    if cursor < len(value):
        segments.append((cursor, len(value)))
    for seg_start, seg_end in segments:
        seg = value[seg_start:seg_end]
        for pat, label, prio in _NUMERIC_PII_RES:
            for m in pat.finditer(seg):
                spans.append((seg_start + m.start(), seg_start + m.end(), label, prio))
        for m in _GENERIC_PHONE_RE.finditer(seg):
            if sum("0" <= ch <= "9" or "\uff10" <= ch <= "\uff19" for ch in m.group(0)) >= 10:
                spans.append((seg_start + m.start(), seg_start + m.end(), "[REDACTED_PHONE]", 4))
    return spans


def _merge_spans(spans: list[_Span]) -> list[_Span]:
    if not spans:
        return []
    merged: list[_Span] = []
    for start, end, label, prio in sorted(spans, key=lambda s: (s[0], -(s[1] - s[0]), s[3])):
        if start >= end:
            continue
        if not merged or start >= merged[-1][1]:
            merged.append((start, end, label, prio))
            continue
        m_start, m_end, m_label, m_prio = merged[-1]
        cur_w = end - start
        prev_w = m_end - m_start
        if cur_w > prev_w or (cur_w == prev_w and prio < m_prio):
            m_label, m_prio = label, prio
        merged[-1] = (m_start, max(m_end, end), m_label, m_prio)
    return merged


def _filter_non_overlapping(spans: list[_Span], blockers: list[_Span]) -> list[_Span]:
    """Drop sorted disjoint ``spans`` that touch any sorted disjoint ``blockers`` in O(len(spans)+len(blockers))."""
    if not spans or not blockers:
        return spans
    out: list[_Span] = []
    j = 0
    n_blockers = len(blockers)
    for span in spans:
        s_start, s_end = span[0], span[1]
        while j < n_blockers and blockers[j][1] <= s_start:
            j += 1
        if j < n_blockers and blockers[j][0] < s_end:
            continue
        out.append(span)
    return out


def _apply_spans(value: str, spans: list[_Span]) -> str:
    if not spans:
        return value
    chunks: list[str] = []
    pos = len(value)
    for start, end, label, _ in reversed(spans):
        chunks.append(value[end:pos])
        chunks.append(label)
        pos = start
    chunks.append(value[:pos])
    return "".join(reversed(chunks))


def _image_tokens(image, accounting: dict) -> int:
    cost = int(accounting["image_cost"])
    if cost == 0:
        return 0
    width = image["width"] if isinstance(image, dict) else image.width
    height = image["height"] if isinstance(image, dict) else image.height
    if width is None or height is None:
        return cost
    long_side = max(int(width), int(height), 1)
    cap = max(int(accounting["max_image_dimension"]), 1)
    if long_side <= cap:
        return cost
    scale = long_side / cap
    return math.ceil(cost * scale * scale)
