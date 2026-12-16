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
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from octopus_kb_compound.jsoncanon import canonical_json, sha256_canonical

_LOG = logging.getLogger(__name__)

_VALID_TEXT_F4_MODES = frozenset({"observe", "enforce"})

# Explicit ASCII boundaries (never \b / \w, which treat CJK characters as word chars).
_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}(?![A-Za-z0-9-])"
)
_CN_ID_RE = re.compile(r"(?<![A-Za-z0-9])(?:[0-9]{15}|[0-9]{17}[0-9Xx])(?![A-Za-z0-9])")
_BANK_CARD_RE = re.compile(r"(?<![A-Za-z0-9])[0-9]{13,19}(?![A-Za-z0-9])")
_CN_MOBILE_RE = re.compile(r"(?<![A-Za-z0-9])1[0-9]{10}(?![A-Za-z0-9])")
# Phone matching never crosses newlines ([ \t-] only); handles parenthesized area codes,
# hyphen/space formatted numbers, and plain 10+ digit numbers outside exempt date/time spans.
_GENERIC_PHONE_RE = re.compile(
    r"(?<![A-Za-z0-9])"
    r"(?:"
    r"(?:\+[0-9]{1,3}[ \t-]?)?\([0-9]{2,4}\)[ \t-]?[0-9](?:[ \t-]?[0-9]){5,}"
    r"|"
    r"(?:\+[0-9]{1,3}[ \t-])?[0-9](?:[ \t-]?[0-9]){9,}"
    r")"
    r"(?![A-Za-z0-9])"
)
# Exact ISO date / time spans exempted from numeric PII matching (only the date/time span itself).
_DATE_OR_TIME_RE = re.compile(
    r"(?<![A-Za-z0-9])[0-9]{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])"
    r"(?:[Tt ](?:[01][0-9]|2[0-3]):[0-5][0-9](?::[0-5][0-9](?:\.[0-9]{1,9})?)?"
    r"(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?)?(?![0-9])"
    r"|"
    r"(?<![A-Za-z0-9:])(?:[01]?[0-9]|2[0-3]):[0-5][0-9]"
    r"(?::[0-5][0-9](?:\.[0-9]{1,9})?)?"
    r"(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?(?![0-9])"
)
_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
# Minimum 8-char suffix after sk-/rk- (11 chars total) is the smallest real format
# that masks short provider/test keys and line-wrapped 8-char prefixes (e.g.
# "sk-01234567\n89abcdef") while avoiding short non-secret labels like "sk-dev"
# or "sk-local". Trailing "-" and "_" are permitted because base64url-encoded
# sk-proj-/sk-ant- keys may end with either character.
_API_KEY_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:sk|rk)-[A-Za-z0-9][A-Za-z0-9_-]{7,}(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)
_GITHUB_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:ghp_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,})(?![A-Za-z0-9_-])"
)
_AWS_KEY_RE = re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])")
# RFC 6750 b64token alphabet: ALPHA / DIGIT / "-" / "." / "_" / "~" / "+" / "/" plus trailing "=".
# Runs after prefixed API-key patterns so "token sk-..." masks the key and preserves the label.
_AUTH_SCHEME_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:Bearer|Basic|Token)\s+"
    r"(?=[A-Za-z0-9._~+/=-]{4,})(?=[A-Za-z0-9._~+/-]*[A-Za-z0-9])"
    r"[A-Za-z0-9._~+/-]+=*",
    re.IGNORECASE,
)
_SECRET_RES = (_PRIVATE_KEY_RE, _API_KEY_RE, _GITHUB_TOKEN_RE, _AWS_KEY_RE, _AUTH_SCHEME_RE)


_URL_RE = re.compile(r"https?://(?:\?<redacted>|[^\s\"'<>])+", re.IGNORECASE)


def sanitize_endpoint(endpoint: str) -> str:
    """Return ``scheme://host[:port]/path`` without userinfo and with query redacted."""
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
    query = "?<redacted>" if parsed.query else ""
    return f"{parsed.scheme}://{netloc}{parsed.path}{query}"


def sanitize_diagnostic(text: str, *, max_chars: int | None = None) -> str:
    """Sanitize URLs and redact secrets/PII in diagnostic text."""
    def _replace_url(match: re.Match[str]) -> str:
        raw = match.group(0)
        stripped = raw.rstrip("),.;")
        suffix = raw[len(stripped):]
        return sanitize_endpoint(stripped) + suffix

    cleaned = _URL_RE.sub(_replace_url, str(text or ""))
    cleaned, _ = scan_text(cleaned, "enforce")
    if max_chars is not None:
        cleaned = " ".join(cleaned.split())[:max_chars]
    return cleaned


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
        for entry in self.endpoints:
            if not isinstance(entry, dict):
                raise PolicyError("model policy endpoint entry must be a mapping")
            if "text_f4" in entry:
                _validate_text_f4_mode(entry["text_f4"], allow_none=True)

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
        explicit_mode = _validate_text_f4_mode(entry.get("text_f4"), allow_none=True)
        mode = default_mode if explicit_mode is None else explicit_mode
        redacted: list[str] = []
        hits = 0
        for text in texts:
            scanned, count = scan_text(text, mode)
            redacted.append(scanned)
            hits += count
        return Decision(True, "allowed", hits=hits, texts=tuple(redacted), accounting=dict(accounting))

    def _entry(self, endpoint: str, model: str, endpoint_name: str | None) -> dict | None:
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
        raise PolicyError(f"invalid OCTOPUS_KB_MODEL_POLICY JSON: {exc}") from exc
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
    """Count F4 hits and redact.

    Secret patterns are always enforced (masked) regardless of ``mode``.
    PII patterns are masked when ``mode == "enforce"`` and logged/counted only
    when ``mode == "observe"``. Any other mode raises ``PolicyError``.
    """
    _validate_text_f4_mode(mode, allow_none=False)
    secrets_redacted, secret_hits = _redact_secrets_with_count(value)
    pii_redacted, pii_hits = _redact_pii_with_count(secrets_redacted)
    hits = secret_hits + pii_hits
    if mode == "observe":
        if pii_hits > 0:
            _LOG.info("text_f4 observe: detected %d PII match(es); leaving PII unmasked", pii_hits)
        return secrets_redacted, hits
    return pii_redacted, hits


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


def _validate_text_f4_mode(value: object, *, allow_none: bool = False) -> str | None:
    if value is None and allow_none:
        return None
    if isinstance(value, str) and value in _VALID_TEXT_F4_MODES:
        return value
    raise PolicyError(
        f"invalid text_f4 redaction mode {value!r}: expected exact 'observe' or 'enforce'"
    )


def _redact_secrets_with_count(value: str) -> tuple[str, int]:
    redacted = value
    hits = 0
    for pattern in _SECRET_RES:
        redacted, count = pattern.subn("[REDACTED_SECRET]", redacted)
        hits += count
    return redacted, hits


def _redact_generic_phones(chunk: str) -> tuple[str, int]:
    hits = 0

    def replace(match: re.Match[str]) -> str:
        nonlocal hits
        raw = match.group(0)
        if sum("0" <= ch <= "9" for ch in raw) < 10:
            return raw
        hits += 1
        return "[REDACTED_PHONE]"

    return _GENERIC_PHONE_RE.sub(replace, chunk), hits


def _redact_numeric_pii_chunk(chunk: str) -> tuple[str, int]:
    redacted, id_hits = _CN_ID_RE.subn("[REDACTED_ID]", chunk)
    redacted, card_hits = _BANK_CARD_RE.subn("[REDACTED_CARD]", redacted)
    redacted, mobile_hits = _CN_MOBILE_RE.subn("[REDACTED_PHONE]", redacted)
    redacted, phone_hits = _redact_generic_phones(redacted)
    return redacted, id_hits + card_hits + mobile_hits + phone_hits


def _redact_pii_with_count(value: str) -> tuple[str, int]:
    after_email, email_hits = _EMAIL_RE.subn("[REDACTED_EMAIL]", value)
    parts: list[str] = []
    hits = email_hits
    cursor = 0
    for match in _DATE_OR_TIME_RE.finditer(after_email):
        if match.start() > cursor:
            seg, seg_hits = _redact_numeric_pii_chunk(after_email[cursor : match.start()])
            parts.append(seg)
            hits += seg_hits
        parts.append(match.group(0))
        cursor = match.end()
    if cursor < len(after_email):
        seg, seg_hits = _redact_numeric_pii_chunk(after_email[cursor:])
        parts.append(seg)
        hits += seg_hits
    return "".join(parts), hits


def _count_secret_hits(value: str) -> int:
    return _redact_secrets_with_count(value)[1]


def _count_pii_hits(value: str) -> int:
    return _redact_pii_with_count(value)[1]


def _count_hits(value: str) -> int:
    redacted, secret_hits = _redact_secrets_with_count(value)
    return secret_hits + _redact_pii_with_count(redacted)[1]


def _redact_pii(value: str) -> str:
    return _redact_pii_with_count(value)[0]


def _redact_secrets(value: str) -> str:
    return _redact_secrets_with_count(value)[0]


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
