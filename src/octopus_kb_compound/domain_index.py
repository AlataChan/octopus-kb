"""Shared domain-schema loader, validation, entity index, and relation resolution."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
import hashlib
import importlib.resources as resources
import json
import os
from pathlib import Path
import re
import stat
from typing import Any, Literal
import unicodedata

from jsonschema import Draft202012Validator
import yaml

from octopus_kb_compound.models import LintFinding, PageRecord
from octopus_kb_compound.proposals import ValidateInputError
from octopus_kb_compound.resolver import (
    MANAGED_DIR,
    is_revision_tree,
    require_control_dir,
    stat_stamp,
)
from octopus_kb_compound.yamlcodec import load_frontmatter

DOMAIN_SCHEMA_FILENAME = "domain-schema.yaml"
MAX_SCHEMA_BYTES = 256 * 1024
MAX_YAML_DEPTH = 8
MAX_YAML_COLLECTION_ITEMS = 500
MAX_YAML_SCALAR_CHARS = 500
MAX_YAML_EVENTS = 50_000
MAX_ENTITY_ID_CHARS = 200
MAX_RELATIONS_PER_PAGE = 200
MAX_VARIANT_FINDINGS_PER_GROUP = 50
MAX_ERROR_CHARS = 240

RESERVED_RELATION_NAMES = frozenset({"wikilink", "alias", "related_entities", "relation"})
VALID_FIELD_TYPES = frozenset({"str", "bool", "int", "float", "list"})
PHASE2_TOP_KEYS = frozenset(
    {"scope_aliases", "trees", "enforce_on_propose", "mutually_exclusive_scopes"}
)
PHASE2_RELATION_KEYS = frozenset({"expand", "constraint", "first_check"})
ALLOWED_RELATION_ITEM_KEYS = frozenset({"type", "target", "condition", "via_cause", "note"})
LIST_SHAPED_RESERVED_FIELDS = frozenset({"applies_to", "negative_constraints", "relations"})
RESERVED_FIELDS = frozenset(
    {
        "entity_type",
        "entity_id",
        "component",
        "variant",
        "applies_to",
        "negative_constraints",
        "relations",
    }
)
RESERVED_FIELD_COMPATIBLE_TYPES: dict[str, frozenset[str]] = {
    "entity_type": frozenset({"str"}),
    "entity_id": frozenset({"str"}),
    "component": frozenset({"str"}),
    "variant": frozenset({"str"}),
    "applies_to": frozenset({"list"}),
    "negative_constraints": frozenset({"list"}),
    "relations": frozenset({"list"}),
}

NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
CONFIG_INT_PATTERN = re.compile(r"^[0-9]{1,18}$")
CONFIG_RATIO_PATTERN = re.compile(r"^(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)$")
MAX_TREE_COLUMNS_CFG = 30
PAGE_INT_PATTERN = re.compile(r"^-?[0-9]{1,18}$")
PAGE_FLOAT_PATTERN = re.compile(r"^-?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)$")

ScopeState = Literal["universal", "valid", "invalid"]
RelationOutcome = Literal[
    "valid", "ineligible", "missing", "ambiguous", "endpoint_mismatch", "invalid"
]

_V1_SCHEMA_CACHE: dict[str, Any] | None = None
_V2_SCHEMA_CACHE: dict[str, Any] | None = None


class DomainSchemaError(ValueError):
    """Raised when ``.octopus-kb/domain-schema.yaml`` exists but cannot be safely loaded or validated."""


class DomainIndexLimitError(ValueError):
    """Raised when building a domain index exceeds configured participating-page or relation limits."""


@dataclass(frozen=True, slots=True)
class EntityTypeSpec:
    name: str
    required_fields: tuple[str, ...]
    field_types: dict[str, str]


@dataclass(frozen=True, slots=True)
class RelationTypeSpec:
    name: str
    from_types: tuple[str, ...]
    to_types: tuple[str, ...]
    dangling: str = "error"
    expand: bool = False


@dataclass(frozen=True, slots=True)
class DistinctVariantConfig:
    entity_types: tuple[str, ...]
    key_field: str


@dataclass(frozen=True, slots=True)
class GovernanceChecks:
    distinct_variant: DistinctVariantConfig | None = None
    min_title_chars: int | None = None


@dataclass(frozen=True, slots=True)
class TreeColumnsConfig:
    id: str
    levels: tuple[str, ...]
    standard: str
    condition: str
    scope: str


@dataclass(frozen=True, slots=True)
class TreeConfig:
    entity_type: str
    columns: TreeColumnsConfig
    max_empty_standard_ratio: Decimal


@dataclass(frozen=True, slots=True)
class DomainSchema:
    version: int
    domain: str
    sha256: str
    entity_types: dict[str, EntityTypeSpec]
    relation_types: dict[str, RelationTypeSpec]
    governance_checks: GovernanceChecks
    scope_aliases: dict[str, str] = field(default_factory=dict)
    mutually_exclusive_scopes: tuple[frozenset[str], ...] = ()
    scope_exclusive_group: dict[str, int] = field(default_factory=dict)
    trees: dict[str, TreeConfig] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ResolvedRelation:
    source_path: str
    index: int
    outcome: RelationOutcome
    relation_type: str | None
    raw_target: str | None
    target_path: str | None
    condition: str | None
    via_cause: str | None
    note: str | None
    finding_code: str | None
    finding_severity: str | None
    finding_message: str | None


@dataclass(frozen=True, slots=True)
class TypedEdge:
    source_path: str
    target_path: str
    relation_type: str
    condition: str | None = None
    via_cause: str | None = None
    note: str | None = None

    def dedupe_key(self) -> tuple[str, str, str, str, str, str]:
        return (
            f"page:{self.source_path}",
            f"page:{self.target_path}",
            self.relation_type,
            self.condition or "",
            self.via_cause or "",
            self.note or "",
        )

    def to_export_dict(self) -> dict[str, str]:
        edge: dict[str, str] = {
            "source": f"page:{self.source_path}",
            "target": f"page:{self.target_path}",
            "relation_type": self.relation_type,
        }
        if self.condition:
            edge["condition"] = self.condition
        if self.via_cause:
            edge["via_cause"] = self.via_cause
        if self.note:
            edge["note"] = self.note
        return edge


@dataclass(frozen=True, slots=True)
class DomainPageEntry:
    page: PageRecord
    path: str
    entity_type: str | None
    entity_id: str | None
    identity_valid: bool
    component: str | None
    component_empty: bool
    variant: str | None
    variant_invalid: bool
    scope_state: ScopeState
    applies_to: tuple[str, ...]
    negative_constraints: tuple[str, ...]
    key_field_value: str | None
    field_findings: tuple[LintFinding, ...]
    resolved_relations: tuple[ResolvedRelation, ...]


@dataclass(frozen=True, slots=True)
class DomainIndex:
    schema: DomainSchema
    visible_pages: dict[str, PageRecord]
    id_table: dict[str, tuple[str, ...]]
    identity_valid: dict[str, bool]
    entries: dict[str, DomainPageEntry]
    typed_edges: tuple[TypedEdge, ...]


def _schema_error(code: str, detail: str) -> DomainSchemaError:
    """Build a bounded, single-line DomainSchemaError without echoing untrusted file content."""
    cleaned = "".join(
        ch if not (ch in ("\n", "\r", "\t") or unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp")) else " "
        for ch in f"domain_schema_{code}: {detail}"
    )
    collapsed = " ".join(cleaned.split())
    if len(collapsed) > MAX_ERROR_CHARS:
        collapsed = collapsed[: MAX_ERROR_CHARS - 3].rstrip() + "..."
    return DomainSchemaError(collapsed)


def _schema_path(filename: str = "v1.json"):
    return (
        resources.files("octopus_kb_compound")
        .joinpath("_schemas")
        .joinpath("domain-schema")
        .joinpath(filename)
    )


def _load_v1_json_schema() -> dict[str, Any]:
    global _V1_SCHEMA_CACHE
    if _V1_SCHEMA_CACHE is None:
        _V1_SCHEMA_CACHE = json.loads(_schema_path("v1.json").read_text(encoding="utf-8"))
    return _V1_SCHEMA_CACHE


def _load_v2_json_schema() -> dict[str, Any]:
    global _V2_SCHEMA_CACHE
    if _V2_SCHEMA_CACHE is None:
        _V2_SCHEMA_CACHE = json.loads(_schema_path("v2.json").read_text(encoding="utf-8"))
    return _V2_SCHEMA_CACHE


_BUILTIN_OS_OPEN = os.open
_BUILTIN_OS_STAT = os.stat


def _has_secure_read_support() -> bool:
    return (
        hasattr(os, "O_NOFOLLOW")
        and hasattr(os, "O_DIRECTORY")
        and _BUILTIN_OS_OPEN in os.supports_dir_fd
        and _BUILTIN_OS_STAT in os.supports_dir_fd
        and _BUILTIN_OS_STAT in os.supports_follow_symlinks
    )


def _has_control_chars(value: str) -> bool:
    return any(
        ch in ("\n", "\r", "\t") or unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp")
        for ch in value
    )


def _is_utf8_encodable(value: str) -> bool:
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        return False
    return True


def escape_domain_text(text: str) -> str:
    """Escape control characters, tabs, and line separators as ``\\uXXXX`` for CLI text rows."""
    out: list[str] = []
    for ch in text:
        if ch in ("\n", "\r", "\t") or unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp"):
            code = ord(ch)
            out.append(f"\\u{code:04x}" if code <= 0xFFFF else f"\\U{code:08x}")
        else:
            out.append(ch)
    return "".join(out)


def _norm_text(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def canonical_scope(value: str, schema: DomainSchema) -> str:
    """Canonicalize a scope value: NFKC, casefold, whitespace collapse, then ``scope_aliases``."""
    norm = _norm_text(value)
    if not norm:
        return ""
    return schema.scope_aliases.get(norm, norm)


def load_domain_schema(vault: str | Path) -> DomainSchema | None:
    """Load and validate ``.octopus-kb/domain-schema.yaml`` per plan §3.1.

    Returns ``None`` when ``.octopus-kb/`` or ``domain-schema.yaml`` does not exist.
    Raises ``DomainSchemaError`` on any security, I/O, YAML, or validation failure.
    """
    vault_real = Path(vault).resolve()
    control_dir = vault_real / MANAGED_DIR
    schema_entry = control_dir / DOMAIN_SCHEMA_FILENAME

    # Absence check FIRST (never reads bytes; succeeds on unsupported platforms when absent).
    try:
        os.lstat(schema_entry)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _schema_error(
            "unreadable", f"cannot inspect {DOMAIN_SCHEMA_FILENAME} (errno={exc.errno})"
        ) from exc

    # Leaf entry was positively observed: disappearance now is a control_dir_changed error (N7).
    try:
        st_dir = os.lstat(control_dir)
    except FileNotFoundError as exc:
        raise _schema_error(
            "control_dir_changed",
            f"{MANAGED_DIR} disappeared after {DOMAIN_SCHEMA_FILENAME} was observed",
        ) from exc
    except OSError as exc:
        raise _schema_error(
            "control_dir_unreadable", f"cannot inspect {MANAGED_DIR} (errno={exc.errno})"
        ) from exc
    if stat.S_ISLNK(st_dir.st_mode) or not stat.S_ISDIR(st_dir.st_mode):
        raise _schema_error("control_dir_unsafe", f"{MANAGED_DIR} must be a real directory")

    # Step 6: refuse if platform lacks dir_fd / O_NOFOLLOW (never fall back to insecure read).
    if not _has_secure_read_support():
        raise _schema_error(
            "unsupported_platform",
            "secure loading requires dir_fd and O_NOFOLLOW support",
        )

    raw_bytes = _read_schema_bytes_secure(vault_real)
    sha256 = hashlib.sha256(raw_bytes).hexdigest()

    # Step 7: strict UTF-8 decoding.
    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _schema_error("invalid_utf8", f"{DOMAIN_SCHEMA_FILENAME} is not valid UTF-8") from exc

    parse_text = raw_text[1:] if raw_text.startswith("\ufeff") else raw_text

    # Step 8: inspect YAML events BEFORE constructing Python objects.
    _check_yaml_events(parse_text)

    try:
        raw_data = load_frontmatter(parse_text, empty_value_as_list=False)
    except yaml.constructor.ConstructorError as exc:
        problem = str(getattr(exc, "problem", "") or "")
        if "duplicate key" in problem:
            raise _schema_error("duplicate_key", "duplicate mapping key in domain schema") from exc
        if "unhashable" in problem:
            raise _schema_error("invalid_yaml", "unhashable mapping key in domain schema") from exc
        raise _schema_error("invalid_yaml", "failed to construct domain schema YAML") from exc
    except (yaml.YAMLError, ValueError) as exc:
        raise _schema_error("invalid_yaml", "domain schema must be a valid YAML mapping") from exc

    return _validate_schema_data(raw_data, sha256)


def _close_fd(fd: int, *, suppress_errors: bool) -> None:
    try:
        os.close(fd)
    except OSError:
        if not suppress_errors:
            raise


def _read_schema_bytes_secure(vault_real: Path) -> bytes:
    """Execute §3.1 steps 1–5 with a single error boundary normalizing all OSError failures."""
    try:
        return _read_schema_bytes_secure_inner(vault_real)
    except DomainSchemaError:
        raise
    except NotImplementedError as exc:
        raise _schema_error(
            "unsupported_platform",
            "secure loading requires dir_fd and O_NOFOLLOW support",
        ) from exc
    except OSError as exc:
        errno_part = f" (errno={exc.errno})" if exc.errno is not None else ""
        raise _schema_error(
            "io_error",
            f"I/O error reading {DOMAIN_SCHEMA_FILENAME}{errno_part}",
        ) from exc


def _read_schema_bytes_secure_inner(vault_real: Path) -> bytes:
    # Step 1: lexical & containment validation + control-directory identity capture.
    try:
        ctrl_path = require_control_dir(vault_real, create=False)
    except ValidateInputError as exc:
        raise _schema_error("control_dir_unsafe", f"{MANAGED_DIR} failed containment check") from exc

    st_ctrl = os.lstat(ctrl_path)
    if stat.S_ISLNK(st_ctrl.st_mode) or not stat.S_ISDIR(st_ctrl.st_mode):
        raise _schema_error("control_dir_unsafe", f"{MANAGED_DIR} must be a real directory")
    ctrl_ident = (st_ctrl.st_dev, st_ctrl.st_ino)

    # Step 2: open vault root with O_DIRECTORY, open .octopus-kb relative to root_fd with O_NOFOLLOW.
    root_fd = os.open(vault_real, os.O_RDONLY | os.O_DIRECTORY)
    ctrl_fd: int | None = None
    open_ctrl_failed = True
    try:
        ctrl_fd = os.open(
            MANAGED_DIR,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=root_fd,
        )
        open_ctrl_failed = False
    finally:
        try:
            _close_fd(root_fd, suppress_errors=open_ctrl_failed)
        except OSError:
            if ctrl_fd is not None:
                _close_fd(ctrl_fd, suppress_errors=True)
            raise
    assert ctrl_fd is not None

    ctrl_failed = True
    try:
        fst_ctrl = os.fstat(ctrl_fd)
        if not stat.S_ISDIR(fst_ctrl.st_mode) or (fst_ctrl.st_dev, fst_ctrl.st_ino) != ctrl_ident:
            raise _schema_error(
                "control_dir_changed", f"{MANAGED_DIR} identity changed between check and open"
            )

        # Step 3: lstat leaf relative to verified ctrl_fd (fstatat AT_SYMLINK_NOFOLLOW).
        lst_leaf = os.stat(DOMAIN_SCHEMA_FILENAME, dir_fd=ctrl_fd, follow_symlinks=False)
        if stat.S_ISLNK(lst_leaf.st_mode):
            raise _schema_error("symlink_rejected", f"{DOMAIN_SCHEMA_FILENAME} must not be a symlink")
        if not stat.S_ISREG(lst_leaf.st_mode):
            raise _schema_error("non_regular_file", f"{DOMAIN_SCHEMA_FILENAME} must be a regular file")
        if lst_leaf.st_nlink != 1:
            raise _schema_error("hardlink_rejected", f"{DOMAIN_SCHEMA_FILENAME} must not be hard-linked")
        stamp_lstat = stat_stamp(lst_leaf)

        # Step 4: open leaf relative to ctrl_fd with O_RDONLY | O_NOFOLLOW | O_NONBLOCK.
        open_flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
        leaf_fd = os.open(DOMAIN_SCHEMA_FILENAME, open_flags, dir_fd=ctrl_fd)
        leaf_failed = True
        try:
            fst_before = os.fstat(leaf_fd)
            if not stat.S_ISREG(fst_before.st_mode):
                raise _schema_error("non_regular_file", f"{DOMAIN_SCHEMA_FILENAME} is not a regular file")
            if fst_before.st_nlink != 1:
                raise _schema_error("hardlink_rejected", f"{DOMAIN_SCHEMA_FILENAME} link count must be 1")
            if stat_stamp(fst_before) != stamp_lstat:
                raise _schema_error("changed_before_read", f"{DOMAIN_SCHEMA_FILENAME} changed before read")

            # Step 5: bounded read (256 KiB + 1 to detect oversize) with exact length & stat_stamp recheck.
            limit = MAX_SCHEMA_BYTES + 1
            chunks: list[bytes] = []
            total = 0
            while total < limit:
                chunk = os.read(leaf_fd, min(65536, limit - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)

            if total > MAX_SCHEMA_BYTES:
                raise _schema_error(
                    "too_large", f"{DOMAIN_SCHEMA_FILENAME} exceeds {MAX_SCHEMA_BYTES} byte limit"
                )
            raw_bytes = b"".join(chunks)
            if len(raw_bytes) != fst_before.st_size:
                raise _schema_error(
                    "read_length_mismatch",
                    f"{DOMAIN_SCHEMA_FILENAME} read length does not match file size",
                )
            fst_after = os.fstat(leaf_fd)
            if stat_stamp(fst_after) != stamp_lstat or len(raw_bytes) != fst_after.st_size:
                raise _schema_error(
                    "changed_during_read", f"{DOMAIN_SCHEMA_FILENAME} changed during read"
                )
            leaf_failed = False
        finally:
            _close_fd(leaf_fd, suppress_errors=leaf_failed)
        ctrl_failed = False
        return raw_bytes
    finally:
        _close_fd(ctrl_fd, suppress_errors=ctrl_failed)


def _check_yaml_events(text: str) -> None:
    """Enforce §3.1 step 8 event-level YAML limits before constructing Python objects."""
    event_count = 0
    doc_count = 0
    # Stack entries: [kind ("map" | "seq"), item_count, expecting_map_value]
    stack: list[list[Any]] = []
    try:
        for event in yaml.parse(text, Loader=yaml.BaseLoader):
            event_count += 1
            if event_count > MAX_YAML_EVENTS:
                raise _schema_error(
                    "too_many_events",
                    f"YAML event count exceeds limit of {MAX_YAML_EVENTS}",
                )
            if isinstance(event, yaml.DocumentStartEvent):
                doc_count += 1
                if doc_count > 1:
                    raise _schema_error("multiple_documents", "multi-document YAML is not allowed")
                continue
            if isinstance(event, yaml.AliasEvent):
                raise _schema_error("alias_rejected", "YAML aliases are not allowed in domain schema")
            if getattr(event, "anchor", None) is not None:
                raise _schema_error("anchor_rejected", "YAML anchors are not allowed in domain schema")

            if isinstance(event, (yaml.ScalarEvent, yaml.MappingStartEvent, yaml.SequenceStartEvent)):
                if stack:
                    parent = stack[-1]
                    if parent[0] == "seq":
                        parent[1] += 1
                        if parent[1] > MAX_YAML_COLLECTION_ITEMS:
                            raise _schema_error(
                                "collection_too_large",
                                f"YAML sequence exceeds {MAX_YAML_COLLECTION_ITEMS} items",
                            )
                    else:
                        if not parent[2]:
                            parent[2] = True
                        else:
                            parent[2] = False
                            parent[1] += 1
                            if parent[1] > MAX_YAML_COLLECTION_ITEMS:
                                raise _schema_error(
                                    "collection_too_large",
                                    f"YAML mapping exceeds {MAX_YAML_COLLECTION_ITEMS} entries",
                                )

            if isinstance(event, yaml.ScalarEvent):
                if len(event.value) > MAX_YAML_SCALAR_CHARS:
                    raise _schema_error(
                        "scalar_too_long",
                        f"YAML scalar exceeds {MAX_YAML_SCALAR_CHARS} characters",
                    )
                if not _is_utf8_encodable(event.value):
                    raise _schema_error(
                        "invalid_utf8",
                        "YAML scalar contains characters that cannot be encoded as UTF-8",
                    )
            elif isinstance(event, yaml.MappingStartEvent):
                stack.append(["map", 0, False])
                if len(stack) > MAX_YAML_DEPTH:
                    raise _schema_error(
                        "depth_exceeded",
                        f"YAML nesting depth exceeds limit of {MAX_YAML_DEPTH}",
                    )
            elif isinstance(event, yaml.SequenceStartEvent):
                stack.append(["seq", 0, False])
                if len(stack) > MAX_YAML_DEPTH:
                    raise _schema_error(
                        "depth_exceeded",
                        f"YAML nesting depth exceeds limit of {MAX_YAML_DEPTH}",
                    )
            elif isinstance(event, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
                if stack:
                    stack.pop()
    except DomainSchemaError:
        raise
    except (yaml.YAMLError, ValueError) as exc:
        raise _schema_error("invalid_yaml", "malformed YAML syntax in domain schema") from exc


def _parse_config_int(raw: Any, key_label: str, *, min_value: int, max_value: int) -> int:
    if not isinstance(raw, str) or not CONFIG_INT_PATTERN.fullmatch(raw):
        raise _schema_error("invalid_int", f"{key_label} must be a bounded non-negative integer")
    value = int(raw)
    if value < min_value or value > max_value:
        raise _schema_error(
            "int_out_of_range",
            f"{key_label} must be between {min_value} and {max_value}",
        )
    return value


def _validate_schema_data(raw_data: dict[str, Any], sha256: str) -> DomainSchema:
    if not isinstance(raw_data, dict):
        raise _schema_error("invalid_root", "domain schema root must be a YAML mapping")

    # Dispatch to v2 ONLY after recognizing supported version 2; all other inputs
    # (v1, missing version, malformed/unsupported version) preserve exact v0.8.0 v1
    # error precedence and diagnostics.
    ver_raw = raw_data.get("version")
    if isinstance(ver_raw, str) and CONFIG_INT_PATTERN.fullmatch(ver_raw) and int(ver_raw) == 2:
        return _validate_schema_v2(raw_data, sha256)
    return _validate_schema_v1(raw_data, sha256)


def _validate_schema_v1(raw_data: dict[str, Any], sha256: str) -> DomainSchema:
    # Detect Phase 2 exclusive keys explicitly before JSON Schema validation.
    for key in PHASE2_TOP_KEYS:
        if key in raw_data:
            raise _schema_error(
                "requires_higher_version",
                f"key '{key}' requires a higher schema version (not supported in v1)",
            )
    raw_rels = raw_data.get("relation_types")
    if isinstance(raw_rels, dict):
        for rel_spec in raw_rels.values():
            if isinstance(rel_spec, dict):
                for key in PHASE2_RELATION_KEYS:
                    if key in rel_spec:
                        raise _schema_error(
                            "requires_higher_version",
                            f"relation key '{key}' requires a higher schema version (not supported in v1)",
                        )

    # §3.1.1 Positional scalar conversion before JSON Schema validation.
    converted: dict[str, Any] = dict(raw_data)
    if "version" in converted:
        ver_raw = converted["version"]
        if not isinstance(ver_raw, str) or not CONFIG_INT_PATTERN.fullmatch(ver_raw):
            raise _schema_error("invalid_version", "version must be integer 1")
        ver_int = int(ver_raw)
        if ver_int != 1:
            raise _schema_error(
                "unsupported_version",
                "unsupported schema version (expected 1 or 2)",
            )
        converted["version"] = ver_int

    raw_gov = converted.get("governance_checks")
    if isinstance(raw_gov, dict):
        gov_copy = dict(raw_gov)
        if "min_title_chars" in gov_copy:
            gov_copy["min_title_chars"] = _parse_config_int(
                gov_copy["min_title_chars"],
                "governance_checks.min_title_chars",
                min_value=1,
                max_value=100,
            )
        converted["governance_checks"] = gov_copy

    # Validate against packaged v1.json (Draft 2020-12).
    validator = Draft202012Validator(_load_v1_json_schema())
    errors = sorted(validator.iter_errors(converted), key=lambda e: [str(p) for p in e.absolute_path])
    if errors:
        first = errors[0]
        location = _safe_error_location(first, version=1)
        raise _schema_error(
            "validation_failed",
            f"schema validation failed at {location} ({first.validator})",
        )

    return _build_validated_domain_schema(converted, sha256, version=1)


def _validate_schema_v2(raw_data: dict[str, Any], sha256: str) -> DomainSchema:
    converted: dict[str, Any] = dict(raw_data)
    converted["version"] = 2

    raw_gov = converted.get("governance_checks")
    if isinstance(raw_gov, dict):
        gov_copy = dict(raw_gov)
        if "min_title_chars" in gov_copy:
            gov_copy["min_title_chars"] = _parse_config_int(
                gov_copy["min_title_chars"],
                "governance_checks.min_title_chars",
                min_value=1,
                max_value=100,
            )
        converted["governance_checks"] = gov_copy

    raw_rels = converted.get("relation_types")
    if isinstance(raw_rels, dict):
        rels_copy: dict[str, Any] = {}
        for rel_name, rel_spec in raw_rels.items():
            if isinstance(rel_spec, dict):
                spec_copy = dict(rel_spec)
                if "expand" in spec_copy:
                    raw_exp = spec_copy["expand"]
                    if raw_exp == "true":
                        spec_copy["expand"] = True
                    elif raw_exp == "false":
                        spec_copy["expand"] = False
                    else:
                        raise _schema_error(
                            "invalid_expand",
                            "relation_types.expand must be exact 'true' or 'false'",
                        )
                rels_copy[rel_name] = spec_copy
            else:
                rels_copy[rel_name] = rel_spec
        converted["relation_types"] = rels_copy

    validator = Draft202012Validator(_load_v2_json_schema())
    errors = sorted(validator.iter_errors(converted), key=lambda e: [str(p) for p in e.absolute_path])
    if errors:
        first = errors[0]
        location = _safe_error_location(first, version=2)
        raise _schema_error(
            "validation_failed",
            f"schema validation failed at {location} ({first.validator})",
        )

    # Validate v2 scope_aliases (blank, control chars, normalized key collisions, self-alias, chains/cycles).
    scope_aliases_map: dict[str, str] = {}
    for raw_alias, raw_canon in converted.get("scope_aliases", {}).items():
        if _has_control_chars(raw_alias) or _has_control_chars(raw_canon):
            raise _schema_error("invalid_scope_alias", "scope_aliases entries must not contain control characters")
        if not _is_utf8_encodable(raw_alias) or not _is_utf8_encodable(raw_canon):
            raise _schema_error("invalid_scope_alias", "scope_aliases entries must be valid UTF-8")
        norm_alias = _norm_text(raw_alias)
        norm_canon = _norm_text(raw_canon)
        if not norm_alias or not norm_canon:
            raise _schema_error("blank_scope_alias", "scope_aliases keys and targets must be non-blank")
        if norm_alias in scope_aliases_map:
            raise _schema_error(
                "duplicate_scope_alias",
                "scope_aliases contains keys that collide after normalization",
            )
        if norm_alias == norm_canon:
            raise _schema_error(
                "self_scope_alias",
                "scope_aliases entry cannot map an alias to itself",
            )
        scope_aliases_map[norm_alias] = norm_canon

    for norm_canon in scope_aliases_map.values():
        if norm_canon in scope_aliases_map:
            raise _schema_error(
                "scope_alias_chain",
                "scope_aliases canonical target cannot itself be an alias",
            )

    # Validate v2 mutually_exclusive_scopes (>= 2 distinct canonical members per group; no cross-group overlap).
    exclusive_groups: list[frozenset[str]] = []
    scope_to_group: dict[str, int] = {}
    for group in converted.get("mutually_exclusive_scopes", ()):
        canon_members: set[str] = set()
        for raw_member in group:
            if _has_control_chars(raw_member) or not _is_utf8_encodable(raw_member):
                raise _schema_error(
                    "invalid_exclusive_scope",
                    "mutually_exclusive_scopes member contains invalid characters",
                )
            norm_member = _norm_text(raw_member)
            if not norm_member:
                raise _schema_error(
                    "blank_exclusive_scope",
                    "mutually_exclusive_scopes member must be non-blank",
                )
            canon_members.add(scope_aliases_map.get(norm_member, norm_member))
        if len(canon_members) < 2:
            raise _schema_error(
                "invalid_exclusive_group",
                "mutually_exclusive_scopes group must contain at least two distinct canonical scopes",
            )
        group_idx = len(exclusive_groups)
        for member in sorted(canon_members):
            if member in scope_to_group:
                raise _schema_error(
                    "overlapping_exclusive_group",
                    "a canonical scope cannot appear in more than one mutually_exclusive_scopes group",
                )
            scope_to_group[member] = group_idx
        exclusive_groups.append(frozenset(canon_members))

    # Validate v2 trees configuration (declared entity types, unique normalized columns, bounded ratio).
    trees_map: dict[str, TreeConfig] = {}
    declared_entity_types = set(converted["entity_types"].keys())
    for et_name, tree_body in converted.get("trees", {}).items():
        if et_name not in declared_entity_types:
            raise _schema_error(
                "undeclared_entity_type",
                "trees references an undeclared entity type",
            )
        cols = tree_body["columns"]
        raw_id = cols["id"]
        raw_levels = tuple(cols["levels"])
        raw_std = cols["standard"]
        raw_cond = cols["condition"]
        raw_scope = cols["scope"]
        all_cols = (raw_id, *raw_levels, raw_std, raw_cond, raw_scope)
        if len(all_cols) > MAX_TREE_COLUMNS_CFG:
            raise _schema_error(
                "too_many_tree_columns",
                f"trees columns exceed maximum of {MAX_TREE_COLUMNS_CFG}",
            )
        seen_norm_cols: set[str] = set()
        for col_name in all_cols:
            if _has_control_chars(col_name) or not _is_utf8_encodable(col_name):
                raise _schema_error(
                    "invalid_tree_column",
                    "trees column name contains invalid characters",
                )
            norm_col = _norm_text(col_name)
            if not norm_col:
                raise _schema_error(
                    "blank_tree_column",
                    "trees column name must be non-blank",
                )
            if norm_col in seen_norm_cols:
                raise _schema_error(
                    "duplicate_tree_column",
                    "trees column names must be unique after normalization",
                )
            seen_norm_cols.add(norm_col)

        raw_ratio = tree_body["max_empty_standard_ratio"]
        if (
            not isinstance(raw_ratio, str)
            or len(raw_ratio) > 32
            or not CONFIG_RATIO_PATTERN.fullmatch(raw_ratio)
        ):
            raise _schema_error(
                "invalid_tree_ratio",
                "trees.max_empty_standard_ratio must be a decimal string in [0, 1]",
            )
        try:
            ratio_dec = Decimal(raw_ratio)
        except InvalidOperation as exc:
            raise _schema_error(
                "invalid_tree_ratio",
                "trees.max_empty_standard_ratio must be a finite decimal in [0, 1]",
            ) from exc
        if not ratio_dec.is_finite() or ratio_dec < Decimal("0") or ratio_dec > Decimal("1"):
            raise _schema_error(
                "invalid_tree_ratio",
                "trees.max_empty_standard_ratio must be between 0 and 1",
            )

        trees_map[et_name] = TreeConfig(
            entity_type=et_name,
            columns=TreeColumnsConfig(
                id=raw_id,
                levels=raw_levels,
                standard=raw_std,
                condition=raw_cond,
                scope=raw_scope,
            ),
            max_empty_standard_ratio=ratio_dec,
        )

    return _build_validated_domain_schema(
        converted,
        sha256,
        version=2,
        scope_aliases=scope_aliases_map,
        mutually_exclusive_scopes=tuple(exclusive_groups),
        scope_exclusive_group=scope_to_group,
        trees=trees_map,
    )


def _build_validated_domain_schema(
    converted: dict[str, Any],
    sha256: str,
    *,
    version: int,
    scope_aliases: dict[str, str] | None = None,
    mutually_exclusive_scopes: tuple[frozenset[str], ...] = (),
    scope_exclusive_group: dict[str, int] | None = None,
    trees: dict[str, TreeConfig] | None = None,
) -> DomainSchema:
    # Additional cross-reference and character checks (never echoing untrusted values).
    domain_name: str = converted["domain"]
    if domain_name != domain_name.strip() or _has_control_chars(domain_name):
        raise _schema_error("invalid_domain", "domain must not contain control characters or outer whitespace")

    entity_types: dict[str, EntityTypeSpec] = {}
    for et_name, et_body in converted["entity_types"].items():
        if not NAME_PATTERN.fullmatch(et_name):
            raise _schema_error("invalid_entity_type_name", "invalid entity type name")
        req_fields = tuple(et_body.get("required_fields", ()))
        for field_name in req_fields:
            if field_name != field_name.strip() or _has_control_chars(field_name):
                raise _schema_error("invalid_field_name", "invalid field name in required_fields")
        field_types = dict(et_body.get("field_types", {}))
        for field_name, field_type in field_types.items():
            if field_name != field_name.strip() or _has_control_chars(field_name):
                raise _schema_error("invalid_field_name", "invalid field name in field_types")
            if field_type not in VALID_FIELD_TYPES:
                raise _schema_error("invalid_field_type", "unsupported type in field_types")
            compat = RESERVED_FIELD_COMPATIBLE_TYPES.get(field_name)
            if compat is not None and field_type not in compat:
                raise _schema_error(
                    "reserved_field_type_conflict",
                    f"reserved field '{field_name}' is incompatible with declared type '{field_type}'",
                )
        entity_types[et_name] = EntityTypeSpec(
            name=et_name,
            required_fields=req_fields,
            field_types=field_types,
        )

    relation_types: dict[str, RelationTypeSpec] = {}
    for rel_name, rel_body in converted.get("relation_types", {}).items():
        if not NAME_PATTERN.fullmatch(rel_name):
            raise _schema_error("invalid_relation_type_name", "invalid relation type name")
        if rel_name in RESERVED_RELATION_NAMES:
            raise _schema_error("reserved_relation_name", f"relation name '{rel_name}' is reserved")
        from_types = tuple(rel_body["from"])
        to_types = tuple(rel_body["to"])
        for ref in (*from_types, *to_types):
            if ref not in entity_types:
                raise _schema_error(
                    "undeclared_entity_type",
                    "relation_types references an undeclared entity type",
                )
        relation_types[rel_name] = RelationTypeSpec(
            name=rel_name,
            from_types=from_types,
            to_types=to_types,
            dangling=rel_body.get("dangling", "error"),
            expand=bool(rel_body.get("expand", False)) if version >= 2 else False,
        )

    gov_data = converted.get("governance_checks") or {}
    distinct_cfg: DistinctVariantConfig | None = None
    if "distinct_variant" in gov_data:
        dv = gov_data["distinct_variant"]
        dv_types = tuple(dv["entity_types"])
        dv_key = dv["key_field"]
        if dv_key != dv_key.strip() or _has_control_chars(dv_key):
            raise _schema_error("invalid_key_field", "distinct_variant.key_field is invalid")
        if dv_key in LIST_SHAPED_RESERVED_FIELDS:
            raise _schema_error(
                "invalid_key_field",
                "distinct_variant.key_field cannot be a list-shaped reserved field",
            )
        for ref in dv_types:
            if ref not in entity_types:
                raise _schema_error(
                    "undeclared_entity_type",
                    "governance_checks.distinct_variant references an undeclared entity type",
                )
            declared_ft = entity_types[ref].field_types.get(dv_key)
            if declared_ft is not None and declared_ft != "str":
                raise _schema_error(
                    "key_field_type_conflict",
                    "governance_checks.distinct_variant.key_field must be declared as str",
                )
        distinct_cfg = DistinctVariantConfig(entity_types=dv_types, key_field=dv_key)

    governance = GovernanceChecks(
        distinct_variant=distinct_cfg,
        min_title_chars=gov_data.get("min_title_chars"),
    )

    return DomainSchema(
        version=version,
        domain=domain_name,
        sha256=sha256,
        entity_types=entity_types,
        relation_types=relation_types,
        governance_checks=governance,
        scope_aliases=dict(scope_aliases) if scope_aliases else {},
        mutually_exclusive_scopes=mutually_exclusive_scopes,
        scope_exclusive_group=dict(scope_exclusive_group) if scope_exclusive_group else {},
        trees=dict(trees) if trees else {},
    )


_V1_SAFE_ERROR_SEGMENTS = frozenset(
    {
        "version",
        "domain",
        "entity_types",
        "relation_types",
        "governance_checks",
        "required_fields",
        "field_types",
        "from",
        "to",
        "dangling",
        "distinct_variant",
        "key_field",
        "min_title_chars",
    }
)
_V2_SAFE_ERROR_SEGMENTS = _V1_SAFE_ERROR_SEGMENTS | frozenset(
    {
        "expand",
        "scope_aliases",
        "mutually_exclusive_scopes",
        "trees",
        "columns",
        "id",
        "levels",
        "standard",
        "condition",
        "scope",
        "max_empty_standard_ratio",
    }
)


def _safe_error_location(error, *, version: int = 1) -> str:
    """Return a sanitized schema path string without echoing arbitrary untrusted key strings."""
    known_segments = _V1_SAFE_ERROR_SEGMENTS if version == 1 else _V2_SAFE_ERROR_SEGMENTS
    parts: list[str] = []
    for seg in error.absolute_path:
        if isinstance(seg, int):
            parts.append(f"[{seg}]")
        elif isinstance(seg, str) and seg in known_segments:
            parts.append(seg)
        else:
            parts.append("<key>")
    return ".".join(parts) if parts else "<root>"


def _is_visible_wiki_page(path: str) -> bool:
    return path.startswith("wiki/") and not is_revision_tree(path)


def _is_empty_missing_or_empty_list(value: Any) -> bool:
    return value is None or value == []


def _is_blank_str(value: Any) -> bool:
    return isinstance(value, str) and not value.strip()


def _validate_typed_value(raw: Any, expected_type: str) -> bool:
    if expected_type == "str":
        return isinstance(raw, str) and bool(raw.strip())
    if expected_type == "bool":
        if isinstance(raw, bool):
            return True
        return isinstance(raw, str) and raw.lower() in ("true", "false")
    if expected_type == "int":
        if isinstance(raw, bool):
            return False
        if isinstance(raw, int):
            return -10**18 < raw < 10**18
        return isinstance(raw, str) and bool(PAGE_INT_PATTERN.fullmatch(raw))
    if expected_type == "float":
        if isinstance(raw, bool):
            return False
        return (
            isinstance(raw, str)
            and len(raw) <= 32
            and bool(PAGE_FLOAT_PATTERN.fullmatch(raw))
        )
    if expected_type == "list":
        return isinstance(raw, list) and len(raw) > 0
    return False


def build_domain_index(
    pages: list[PageRecord],
    schema: DomainSchema,
    *,
    max_participating_pages: int | None = None,
    max_raw_relations: int | None = None,
) -> DomainIndex:
    """Build the three shared lookup tables and resolve relations from ``pages``."""
    visible_pages: dict[str, PageRecord] = {}
    participating_pages: list[PageRecord] = []
    raw_relation_total = 0

    for page in pages:
        if not _is_visible_wiki_page(page.path):
            continue
        visible_pages[page.path] = page
        if "entity_type" in page.frontmatter and page.frontmatter["entity_type"] is not None:
            participating_pages.append(page)
            if (
                max_participating_pages is not None
                and len(participating_pages) > max_participating_pages
            ):
                raise DomainIndexLimitError(
                    f"domain_index_limit_exceeded: participating pages exceed limit of {max_participating_pages}"
                )
            if max_raw_relations is not None:
                rels_raw = page.frontmatter.get("relations")
                if isinstance(rels_raw, list):
                    raw_relation_total += len(rels_raw)
                    if raw_relation_total > max_raw_relations:
                        raise DomainIndexLimitError(
                            f"domain_index_limit_exceeded: raw relation entries exceed limit of {max_raw_relations}"
                        )

    # Pass 1: validate entity_type & entity_id to populate id_table and identity_valid.
    prelim_et: dict[str, str | None] = {}
    prelim_eid: dict[str, str | None] = {}
    prelim_findings: dict[str, list[LintFinding]] = {}
    id_buckets: dict[str, list[str]] = defaultdict(list)

    for page in participating_pages:
        fm = page.frontmatter
        p_findings: list[LintFinding] = []
        et_raw = fm.get("entity_type")
        declared_et: str | None = None
        if not isinstance(et_raw, str) or not et_raw.strip():
            p_findings.append(
                LintFinding(
                    code="DOMAIN_INVALID_FIELD",
                    path=page.path,
                    message="field 'entity_type' must be a non-empty string",
                    severity="error",
                )
            )
        elif not _is_utf8_encodable(et_raw):
            p_findings.append(
                LintFinding(
                    code="DOMAIN_INVALID_FIELD",
                    path=page.path,
                    message="field 'entity_type' contains invalid UTF-8 characters",
                    severity="error",
                )
            )
        elif et_raw != et_raw.strip() or et_raw not in schema.entity_types:
            p_findings.append(
                LintFinding(
                    code="DOMAIN_UNKNOWN_ENTITY_TYPE",
                    path=page.path,
                    message=f"unknown entity_type '{et_raw}'",
                    severity="error",
                )
            )
        else:
            declared_et = et_raw

        valid_eid: str | None = None
        if "entity_id" not in fm or _is_empty_missing_or_empty_list(fm.get("entity_id")) or _is_blank_str(fm.get("entity_id")):
            p_findings.append(
                LintFinding(
                    code="DOMAIN_MISSING_REQUIRED_FIELD",
                    path=page.path,
                    message="missing required field 'entity_id'",
                    severity="error",
                )
            )
        else:
            eid_raw = fm["entity_id"]
            if isinstance(eid_raw, str) and eid_raw.strip() and _is_utf8_encodable(eid_raw):
                # Keep raw non-blank UTF-8 string candidates in id_table independently of identity validity (N1).
                id_buckets[eid_raw].append(page.path)
            if not isinstance(eid_raw, str):
                p_findings.append(
                    LintFinding(
                        code="DOMAIN_INVALID_FIELD",
                        path=page.path,
                        message="field 'entity_id' must be a string",
                        severity="error",
                    )
                )
            elif not _is_utf8_encodable(eid_raw):
                p_findings.append(
                    LintFinding(
                        code="DOMAIN_INVALID_FIELD",
                        path=page.path,
                        message="field 'entity_id' contains invalid UTF-8 characters",
                        severity="error",
                    )
                )
            elif eid_raw != eid_raw.strip():
                p_findings.append(
                    LintFinding(
                        code="DOMAIN_INVALID_FIELD",
                        path=page.path,
                        message="field 'entity_id' must not have leading or trailing whitespace",
                        severity="error",
                    )
                )
            elif len(eid_raw) > MAX_ENTITY_ID_CHARS:
                p_findings.append(
                    LintFinding(
                        code="DOMAIN_INVALID_FIELD",
                        path=page.path,
                        message=f"field 'entity_id' exceeds {MAX_ENTITY_ID_CHARS} characters",
                        severity="error",
                    )
                )
            elif _has_control_chars(eid_raw):
                p_findings.append(
                    LintFinding(
                        code="DOMAIN_INVALID_FIELD",
                        path=page.path,
                        message="field 'entity_id' must not contain control characters",
                        severity="error",
                    )
                )
            elif eid_raw.startswith("page:"):
                p_findings.append(
                    LintFinding(
                        code="DOMAIN_INVALID_FIELD",
                        path=page.path,
                        message="field 'entity_id' must not start with 'page:'",
                        severity="error",
                    )
                )
            else:
                valid_eid = eid_raw

        prelim_et[page.path] = declared_et
        prelim_eid[page.path] = valid_eid
        prelim_findings[page.path] = p_findings

    id_table: dict[str, tuple[str, ...]] = {
        eid: tuple(sorted(paths)) for eid, paths in id_buckets.items()
    }
    identity_valid: dict[str, bool] = {}
    for page in participating_pages:
        et = prelim_et[page.path]
        eid = prelim_eid[page.path]
        identity_valid[page.path] = (
            et is not None and eid is not None and len(id_table[eid]) == 1
        )

    dv_cfg = schema.governance_checks.distinct_variant

    # Pass 2: validate remaining fields & resolve relations (only for identity-valid pages).
    entries: dict[str, DomainPageEntry] = {}
    edge_map: dict[tuple[str, str, str, str, str, str], TypedEdge] = {}

    for page in participating_pages:
        fm = page.frontmatter
        p_findings = list(prelim_findings[page.path])
        declared_et = prelim_et[page.path]
        et_spec = schema.entity_types.get(declared_et) if declared_et is not None else None
        req_set = set(et_spec.required_fields) if et_spec is not None else set()
        ft_map = et_spec.field_types if et_spec is not None else {}
        is_valid = identity_valid[page.path]

        dv_key_field: str | None = None
        if (
            dv_cfg is not None
            and declared_et is not None
            and declared_et in dv_cfg.entity_types
        ):
            dv_key_field = dv_cfg.key_field

        # Reserved field: applies_to (specialized rule takes precedence).
        scope_state, applies_to_norm, scope_finding = _validate_applies_to(
            page.path,
            fm,
            required="applies_to" in req_set,
        )
        if scope_finding is not None:
            p_findings.append(scope_finding)

        # Reserved fields: component & variant.
        comp_val, comp_empty, comp_finding = _validate_reserved_str_field(
            page.path,
            fm,
            "component",
            required="component" in req_set,
            is_key_field=dv_key_field == "component",
        )
        if comp_finding is not None:
            p_findings.append(comp_finding)

        var_val, var_empty, var_finding = _validate_reserved_str_field(
            page.path,
            fm,
            "variant",
            required="variant" in req_set,
            is_key_field=dv_key_field == "variant",
        )
        var_invalid = var_finding is not None and var_finding.code == "DOMAIN_INVALID_FIELD"
        if var_finding is not None:
            p_findings.append(var_finding)

        # Reserved field: negative_constraints.
        neg_val, neg_finding = _validate_negative_constraints(
            page.path,
            fm,
            required="negative_constraints" in req_set,
        )
        if neg_finding is not None:
            p_findings.append(neg_finding)

        # Other required_fields, field_types, and distinct_variant.key_field (at most one finding per field).
        extra_field_names: list[str] = []
        seen_extra: set[str] = set()
        if et_spec is not None:
            for fname in (*et_spec.required_fields, *sorted(et_spec.field_types)):
                if fname not in RESERVED_FIELDS and fname not in seen_extra:
                    seen_extra.add(fname)
                    extra_field_names.append(fname)
        if dv_key_field is not None and dv_key_field not in RESERVED_FIELDS and dv_key_field not in seen_extra:
            seen_extra.add(dv_key_field)
            extra_field_names.append(dv_key_field)

        validated_extra_str: dict[str, str | None] = {}
        for fname in extra_field_names:
            is_dv_key = fname == dv_key_field
            expected_type = "str" if is_dv_key else ft_map.get(fname)
            f_val, f_finding = _validate_generic_field(
                page.path,
                fm,
                fname,
                required=fname in req_set,
                expected_type=expected_type,
                is_key_field=is_dv_key,
            )
            if f_finding is not None:
                p_findings.append(f_finding)
            if isinstance(f_val, str):
                validated_extra_str[fname] = f_val

        # Determine key_field value for distinct_variant (if applicable).
        key_field_value: str | None = None
        if dv_key_field is not None:
            if dv_key_field == "component":
                key_field_value = comp_val
            elif dv_key_field == "variant":
                key_field_value = var_val
            elif dv_key_field == "entity_id":
                key_field_value = prelim_eid[page.path]
            elif dv_key_field == "entity_type":
                key_field_value = declared_et
            else:
                key_field_value = validated_extra_str.get(dv_key_field)

        # Reserved field: relations (only resolved for identity-valid pages).
        resolved_rels: list[ResolvedRelation] = []
        if is_valid:
            assert declared_et is not None
            rels_present = "relations" in fm and fm["relations"] is not None
            rels_raw = fm.get("relations")
            if not rels_present or rels_raw == []:
                if "relations" in req_set:
                    p_findings.append(
                        LintFinding(
                            code="DOMAIN_MISSING_REQUIRED_FIELD",
                            path=page.path,
                            message="missing required field 'relations'",
                            severity="error",
                        )
                    )
            elif not isinstance(rels_raw, list):
                p_findings.append(
                    LintFinding(
                        code="DOMAIN_INVALID_FIELD",
                        path=page.path,
                        message="field 'relations' must be a list of mappings",
                        severity="error",
                    )
                )
            elif len(rels_raw) > MAX_RELATIONS_PER_PAGE:
                p_findings.append(
                    LintFinding(
                        code="DOMAIN_INVALID_FIELD",
                        path=page.path,
                        message=f"field 'relations' exceeds maximum of {MAX_RELATIONS_PER_PAGE} items",
                        severity="error",
                    )
                )
            else:
                for rel_idx, item in enumerate(rels_raw):
                    resolved = _resolve_relation_item(
                        source_path=page.path,
                        source_entity_type=declared_et,
                        index=rel_idx,
                        item=item,
                        schema=schema,
                        visible_pages=visible_pages,
                        id_table=id_table,
                        identity_valid=identity_valid,
                        prelim_et=prelim_et,
                    )
                    resolved_rels.append(resolved)
                    if resolved.outcome == "valid":
                        assert resolved.target_path is not None
                        assert resolved.relation_type is not None
                        edge = TypedEdge(
                            source_path=page.path,
                            target_path=resolved.target_path,
                            relation_type=resolved.relation_type,
                            condition=resolved.condition,
                            via_cause=resolved.via_cause,
                            note=resolved.note,
                        )
                        edge_map.setdefault(edge.dedupe_key(), edge)

        entries[page.path] = DomainPageEntry(
            page=page,
            path=page.path,
            entity_type=declared_et,
            entity_id=prelim_eid[page.path],
            identity_valid=is_valid,
            component=comp_val,
            component_empty=comp_empty,
            variant=var_val,
            variant_invalid=var_invalid,
            scope_state=scope_state,
            applies_to=applies_to_norm,
            negative_constraints=neg_val,
            key_field_value=key_field_value,
            field_findings=tuple(p_findings),
            resolved_relations=tuple(resolved_rels),
        )

    sorted_edges = tuple(edge_map[key] for key in sorted(edge_map))
    return DomainIndex(
        schema=schema,
        visible_pages=visible_pages,
        id_table=id_table,
        identity_valid=identity_valid,
        entries=entries,
        typed_edges=sorted_edges,
    )


def _validate_applies_to(
    path: str,
    fm: dict[str, Any],
    *,
    required: bool,
) -> tuple[ScopeState, tuple[str, ...], LintFinding | None]:
    if "applies_to" not in fm or _is_empty_missing_or_empty_list(fm.get("applies_to")):
        if required:
            return (
                "invalid",
                (),
                LintFinding(
                    code="DOMAIN_MISSING_REQUIRED_FIELD",
                    path=path,
                    message="missing required field 'applies_to'",
                    severity="error",
                ),
            )
        return "universal", (), None

    raw = fm["applies_to"]
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return (
                "invalid",
                (),
                LintFinding(
                    code="DOMAIN_INVALID_FIELD",
                    path=path,
                    message="field 'applies_to' must not be blank",
                    severity="error",
                ),
            )
        if not _is_utf8_encodable(stripped):
            return (
                "invalid",
                (),
                LintFinding(
                    code="DOMAIN_INVALID_FIELD",
                    path=path,
                    message="field 'applies_to' contains invalid UTF-8 characters",
                    severity="error",
                ),
            )
        return "valid", (stripped,), None

    if isinstance(raw, list):
        normalized: list[str] = []
        for item in raw:
            if not isinstance(item, str) or not item.strip():
                return (
                    "invalid",
                    (),
                    LintFinding(
                        code="DOMAIN_INVALID_FIELD",
                        path=path,
                        message="field 'applies_to' contains an invalid or blank element",
                        severity="error",
                    ),
                )
            if not _is_utf8_encodable(item):
                return (
                    "invalid",
                    (),
                    LintFinding(
                        code="DOMAIN_INVALID_FIELD",
                        path=path,
                        message="field 'applies_to' contains invalid UTF-8 characters",
                        severity="error",
                    ),
                )
            normalized.append(item.strip())
        return "valid", tuple(normalized), None

    return (
        "invalid",
        (),
        LintFinding(
            code="DOMAIN_INVALID_FIELD",
            path=path,
            message="field 'applies_to' must be a string or list of strings",
            severity="error",
        ),
    )


def _validate_reserved_str_field(
    path: str,
    fm: dict[str, Any],
    field_name: str,
    *,
    required: bool,
    is_key_field: bool = False,
) -> tuple[str | None, bool, LintFinding | None]:
    present = field_name in fm and fm[field_name] is not None
    raw = fm.get(field_name)
    is_empty = not present or _is_empty_missing_or_empty_list(raw) or _is_blank_str(raw)
    if is_empty:
        if required:
            return (
                None,
                True,
                LintFinding(
                    code="DOMAIN_MISSING_REQUIRED_FIELD",
                    path=path,
                    message=f"missing required field '{field_name}'",
                    severity="error",
                ),
            )
        if is_key_field and present:
            return (
                None,
                True,
                LintFinding(
                    code="DOMAIN_INVALID_FIELD",
                    path=path,
                    message=f"field '{field_name}' must be a non-empty string",
                    severity="error",
                ),
            )
        return None, True, None

    if not isinstance(raw, str):
        return (
            None,
            False,
            LintFinding(
                code="DOMAIN_INVALID_FIELD",
                path=path,
                message=f"field '{field_name}' must be a string",
                severity="error",
            ),
        )
    if not _is_utf8_encodable(raw):
        return (
            None,
            False,
            LintFinding(
                code="DOMAIN_INVALID_FIELD",
                path=path,
                message=f"field '{field_name}' contains invalid UTF-8 characters",
                severity="error",
            ),
        )
    return raw, False, None


def _validate_negative_constraints(
    path: str,
    fm: dict[str, Any],
    *,
    required: bool,
) -> tuple[tuple[str, ...], LintFinding | None]:
    if "negative_constraints" not in fm or _is_empty_missing_or_empty_list(
        fm.get("negative_constraints")
    ):
        if required:
            return (
                (),
                LintFinding(
                    code="DOMAIN_MISSING_REQUIRED_FIELD",
                    path=path,
                    message="missing required field 'negative_constraints'",
                    severity="error",
                ),
            )
        return (), None

    raw = fm["negative_constraints"]
    if not isinstance(raw, list) or not all(isinstance(item, str) and item.strip() for item in raw):
        return (
            (),
            LintFinding(
                code="DOMAIN_INVALID_FIELD",
                path=path,
                message="field 'negative_constraints' must be a list of non-empty strings",
                severity="error",
            ),
        )
    if not all(_is_utf8_encodable(item) for item in raw):
        return (
            (),
            LintFinding(
                code="DOMAIN_INVALID_FIELD",
                path=path,
                message="field 'negative_constraints' contains invalid UTF-8 characters",
                severity="error",
            ),
        )
    return tuple(raw), None


def _validate_generic_field(
    path: str,
    fm: dict[str, Any],
    field_name: str,
    *,
    required: bool,
    expected_type: str | None,
    is_key_field: bool = False,
) -> tuple[Any, LintFinding | None]:
    present = field_name in fm and fm[field_name] is not None
    if not present:
        if required:
            return (
                None,
                LintFinding(
                    code="DOMAIN_MISSING_REQUIRED_FIELD",
                    path=path,
                    message=f"missing required field '{field_name}'",
                    severity="error",
                ),
            )
        return None, None

    raw = fm[field_name]
    if _is_empty_missing_or_empty_list(raw):
        if required:
            return (
                None,
                LintFinding(
                    code="DOMAIN_MISSING_REQUIRED_FIELD",
                    path=path,
                    message=f"missing required field '{field_name}'",
                    severity="error",
                ),
            )
        if is_key_field:
            return (
                None,
                LintFinding(
                    code="DOMAIN_INVALID_FIELD",
                    path=path,
                    message=f"field '{field_name}' must be a non-empty string",
                    severity="error",
                ),
            )
        return None, None

    if _is_blank_str(raw):
        if expected_type in (None, "str"):
            if required:
                return (
                    None,
                    LintFinding(
                        code="DOMAIN_MISSING_REQUIRED_FIELD",
                        path=path,
                        message=f"missing required field '{field_name}'",
                        severity="error",
                    ),
                )
            if is_key_field:
                return (
                    None,
                    LintFinding(
                        code="DOMAIN_INVALID_FIELD",
                        path=path,
                        message=f"field '{field_name}' must be a non-empty string",
                        severity="error",
                    ),
                )
            return None, None
        return (
            None,
            LintFinding(
                code="DOMAIN_INVALID_FIELD",
                path=path,
                message=f"field '{field_name}' does not match declared type '{expected_type}'",
                severity="error",
            ),
        )

    if expected_type is not None and not _validate_typed_value(raw, expected_type):
        return (
            None,
            LintFinding(
                code="DOMAIN_INVALID_FIELD",
                path=path,
                message=f"field '{field_name}' does not match declared type '{expected_type}'",
                severity="error",
            ),
        )
    if (isinstance(raw, str) and not _is_utf8_encodable(raw)) or (
        isinstance(raw, list)
        and any(isinstance(item, str) and not _is_utf8_encodable(item) for item in raw)
    ):
        return (
            None,
            LintFinding(
                code="DOMAIN_INVALID_FIELD",
                path=path,
                message=f"field '{field_name}' contains invalid UTF-8 characters",
                severity="error",
            ),
        )
    return raw, None


def _resolve_relation_item(
    *,
    source_path: str,
    source_entity_type: str,
    index: int,
    item: Any,
    schema: DomainSchema,
    visible_pages: dict[str, PageRecord],
    id_table: dict[str, tuple[str, ...]],
    identity_valid: dict[str, bool],
    prelim_et: dict[str, str | None],
) -> ResolvedRelation:
    def _result(
        outcome: RelationOutcome,
        *,
        rel_type: str | None = None,
        target: str | None = None,
        target_path: str | None = None,
        condition: str | None = None,
        via_cause: str | None = None,
        note: str | None = None,
        finding_code: str | None = None,
        finding_severity: str | None = None,
        finding_message: str | None = None,
    ) -> ResolvedRelation:
        return ResolvedRelation(
            source_path=source_path,
            index=index,
            outcome=outcome,
            relation_type=rel_type,
            raw_target=target,
            target_path=target_path,
            condition=condition,
            via_cause=via_cause,
            note=note,
            finding_code=finding_code,
            finding_severity=finding_severity,
            finding_message=finding_message,
        )

    def _invalid(msg: str, rel_type: str | None = None, target: str | None = None) -> ResolvedRelation:
        return _result(
            "invalid",
            rel_type=rel_type,
            target=target,
            finding_code="DOMAIN_INVALID_RELATION",
            finding_severity="error",
            finding_message=msg,
        )

    # Step 0: shape and relation type check ALWAYS precedes target lookup.
    if not isinstance(item, dict):
        return _invalid(f"relation[{index}] must be a mapping")

    if any(not isinstance(k, str) or k not in ALLOWED_RELATION_ITEM_KEYS for k in item):
        return _invalid(f"relation[{index}] contains unsupported key")

    rel_type = item.get("type")
    if (
        not isinstance(rel_type, str)
        or not rel_type
        or rel_type != rel_type.strip()
        or _has_control_chars(rel_type)
        or not _is_utf8_encodable(rel_type)
    ):
        return _invalid(f"relation[{index}] has invalid 'type'")
    if rel_type not in schema.relation_types:
        return _invalid(f"relation[{index}] uses undeclared relation type '{rel_type}'")

    target = item.get("target")
    if (
        not isinstance(target, str)
        or not target
        or target != target.strip()
        or _has_control_chars(target)
        or not _is_utf8_encodable(target)
    ):
        return _invalid(f"relation[{index}] has invalid 'target'", rel_type=rel_type)

    opt_values: dict[str, str | None] = {"condition": None, "via_cause": None, "note": None}
    for opt_key in ("condition", "via_cause", "note"):
        if opt_key in item:
            val = item[opt_key]
            if not isinstance(val, str) or _has_control_chars(val) or not _is_utf8_encodable(val):
                return _invalid(
                    f"relation[{index}] has invalid '{opt_key}'",
                    rel_type=rel_type,
                    target=target,
                )
            opt_values[opt_key] = val if val.strip() else None

    rel_spec = schema.relation_types[rel_type]
    common = {
        "rel_type": rel_type,
        "target": target,
        "condition": opt_values["condition"],
        "via_cause": opt_values["via_cause"],
        "note": opt_values["note"],
    }

    # Step 1 (page:) & Step 2 (entity_id): locate candidate path.
    candidate_path: str | None = None
    if target.startswith("page:"):
        rel_path = target[len("page:") :]
        if rel_path in visible_pages:
            candidate_path = rel_path
    else:
        candidates = id_table.get(target)
        if candidates and len(candidates) > 1:
            return _result(
                "ambiguous",
                **common,
                finding_code="DOMAIN_AMBIGUOUS_RELATION",
                finding_severity="error",
                finding_message=f"relation '{rel_type}' target '{target}' matches {len(candidates)} pages",
            )
        if candidates:
            candidate_path = candidates[0]

    # Unified missing / ineligible / endpoint_mismatch / valid outcomes.
    if candidate_path is None:
        return _result(
            "missing",
            **common,
            finding_code="DOMAIN_DANGLING_RELATION",
            finding_severity=rel_spec.dangling,
            finding_message=f"relation '{rel_type}' target '{target}' not found",
        )
    if not identity_valid.get(candidate_path, False):
        return _result(
            "ineligible",
            **common,
            finding_code="DOMAIN_INELIGIBLE_RELATION_TARGET",
            finding_severity="error",
            finding_message=f"relation '{rel_type}' target '{target}' is not identity-valid",
        )

    # Step 3: endpoint entity_type check.
    target_et = prelim_et.get(candidate_path)
    if source_entity_type not in rel_spec.from_types or target_et not in rel_spec.to_types:
        return _result(
            "endpoint_mismatch",
            **common,
            finding_code="DOMAIN_RELATION_ENDPOINT_MISMATCH",
            finding_severity="error",
            finding_message=(
                f"relation '{rel_type}' does not allow {source_entity_type} -> {target_et}"
            ),
        )

    return _result("valid", target_path=candidate_path, **common)


def _find_variant_conflicts(
    group_entries: list[DomainPageEntry],
    schema: DomainSchema,
) -> list[DomainPageEntry]:
    """Return conflicting entries in one ``(key, variant)`` group using linear bucket indexing."""
    if len(group_entries) < 2:
        return []
    if any(e.scope_state == "universal" for e in group_entries):
        return list(group_entries)
    scope_buckets: dict[str, list[DomainPageEntry]] = defaultdict(list)
    for entry in group_entries:
        seen_scopes = {canonical_scope(sc, schema) for sc in entry.applies_to}
        for sc in seen_scopes:
            scope_buckets[sc].append(entry)
    conflicting_paths: set[str] = set()
    for bucket in scope_buckets.values():
        if len(bucket) >= 2:
            for entry in bucket:
                conflicting_paths.add(entry.path)
    return [e for e in group_entries if e.path in conflicting_paths]


def lint_domain_pages(pages: list[PageRecord], index: DomainIndex) -> list[LintFinding]:
    """Compute domain-level lint findings using the pre-built ``DomainIndex``."""
    del pages  # All visible and participating pages are already captured in index.
    findings: list[LintFinding] = []

    # 1. Per-page field findings and relation findings.
    for path in sorted(index.entries):
        entry = index.entries[path]
        findings.extend(entry.field_findings)
        for rel in entry.resolved_relations:
            if rel.finding_code is not None and rel.finding_message is not None:
                findings.append(
                    LintFinding(
                        code=rel.finding_code,
                        path=entry.path,
                        message=rel.finding_message,
                        severity=rel.finding_severity or "error",
                    )
                )

    # 2. Duplicate entity_id findings (one finding per participating page; no exposed paths tuple).
    for eid in sorted(index.id_table):
        dup_paths = index.id_table[eid]
        if len(dup_paths) > 1:
            count = len(dup_paths)
            for path in dup_paths:
                findings.append(
                    LintFinding(
                        code="DOMAIN_DUPLICATE_ENTITY_ID",
                        path=path,
                        message=f"duplicate entity_id '{eid}' shared by {count} pages",
                        severity="error",
                    )
                )

    # 3. Distinct variant governance check (linear inverted index per group).
    dv_cfg = index.schema.governance_checks.distinct_variant
    if dv_cfg is not None:
        dv_types = set(dv_cfg.entity_types)
        groups: dict[tuple[str, str], list[DomainPageEntry]] = defaultdict(list)
        for path in sorted(index.entries):
            entry = index.entries[path]
            if not entry.identity_valid:
                continue
            if entry.entity_type not in dv_types:
                continue
            if entry.key_field_value is None:
                continue
            if entry.variant_invalid or entry.scope_state == "invalid":
                continue
            norm_key = _norm_text(entry.key_field_value)
            norm_var = _norm_text(entry.variant) if entry.variant is not None else ""
            groups[(norm_key, norm_var)].append(entry)

        for (norm_key, norm_var), group_entries in sorted(groups.items()):
            conflicting = _find_variant_conflicts(group_entries, index.schema)
            if not conflicting:
                continue
            conflicting.sort(key=lambda e: e.path)
            total = len(conflicting)
            reported = conflicting[:MAX_VARIANT_FINDINGS_PER_GROUP]
            omitted = total - len(reported)
            suffix = f" ({omitted} more omitted)" if omitted > 0 else ""
            var_label = norm_var if norm_var else "<default>"
            for entry in reported:
                findings.append(
                    LintFinding(
                        code="DOMAIN_UNDIFFERENTIATED_VARIANT",
                        path=entry.path,
                        message=(
                            f"undifferentiated variant for {dv_cfg.key_field}='{norm_key}' "
                            f"variant='{var_label}' across {total} overlapping pages{suffix}"
                        ),
                        severity="warning",
                    )
                )

    # 4. Short title governance check.
    min_title_chars = index.schema.governance_checks.min_title_chars
    if min_title_chars is not None:
        for path in sorted(index.entries):
            entry = index.entries[path]
            if len(entry.page.title.strip()) < min_title_chars and entry.component_empty:
                findings.append(
                    LintFinding(
                        code="DOMAIN_SHORT_TITLE",
                        path=entry.path,
                        message=(
                            f"title length is below {min_title_chars} characters "
                            f"and 'component' is empty"
                        ),
                        severity="warning",
                    )
                )

    # 5. Fault-tree lint checks (v2 trees config; CLI domain lint only).
    if index.schema.trees:
        from octopus_kb_compound.domain_trees import lint_domain_trees

        findings.extend(lint_domain_trees(index))

    findings.sort(key=lambda f: (f.path, f.code, f.message))
    return findings


def project_domain_nodes(nodes: list[dict[str, Any]], index: DomainIndex) -> list[dict[str, Any]]:
    """Return nodes with validated domain fields projected only onto identity-valid page nodes."""
    projected: list[dict[str, Any]] = []
    for node in nodes:
        node_id = node.get("id")
        if isinstance(node_id, str) and node_id.startswith("page:"):
            rel_path = node_id[len("page:") :]
            entry = index.entries.get(rel_path)
            if entry is not None and entry.identity_valid:
                updated = dict(node)
                assert entry.entity_id is not None and entry.entity_type is not None
                updated["entity_id"] = entry.entity_id
                updated["entity_type"] = entry.entity_type
                if entry.component is not None:
                    updated["component"] = entry.component
                if entry.variant is not None:
                    updated["variant"] = entry.variant
                if entry.scope_state == "valid" and entry.applies_to:
                    updated["applies_to"] = list(entry.applies_to)
                if entry.negative_constraints:
                    updated["negative_constraints"] = list(entry.negative_constraints)
                projected.append(updated)
                continue
        projected.append(node)
    return projected


def typed_edges_for_export(index: DomainIndex) -> list[dict[str, str]]:
    """Return deduplicated, sorted typed edges for export-graph and MCP kb_export_graph."""
    return [edge.to_export_dict() for edge in index.typed_edges]


def domain_manifest_entry(schema: DomainSchema) -> dict[str, Any]:
    """Return the manifest ``domain_schema`` metadata object."""
    return {
        "version": schema.version,
        "domain": schema.domain,
        "sha256": schema.sha256,
    }


def domain_neighbor_entries(
    target_path: str, index: DomainIndex
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return ``(inbound_rows, outbound_rows)`` for typed relations sorted by ``(path, relation_type)``."""
    inbound_counts: dict[tuple[str, str], int] = defaultdict(int)
    outbound_pairs: set[tuple[str, str]] = set()

    for edge in index.typed_edges:
        if edge.target_path == target_path:
            inbound_counts[(edge.source_path, edge.relation_type)] += 1
        if edge.source_path == target_path:
            outbound_pairs.add((edge.target_path, edge.relation_type))

    inbound_rows = [
        {
            "path": src_path,
            "via": "relation",
            "relation_type": rel_type,
            "count": count,
        }
        for (src_path, rel_type), count in sorted(inbound_counts.items())
    ]
    outbound_rows = [
        {
            "path": dst_path,
            "via": "relation",
            "relation_type": rel_type,
        }
        for dst_path, rel_type in sorted(outbound_pairs)
    ]
    return inbound_rows, outbound_rows
