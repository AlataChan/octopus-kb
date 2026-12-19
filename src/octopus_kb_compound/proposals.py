"""Proposal schema validation and append-only proposal storage."""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from importlib.resources import files
from pathlib import Path
from typing import Any

import jsonschema


_PROPOSAL_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")


class ValidateInputError(ValueError):
    """Raised for invalid user input or unsafe retry state."""


class ValidateRuntimeError(RuntimeError):
    """Raised for unexpected apply/runtime failures."""


class ProposalCollisionError(ValueError):
    """Raised when a proposal id would overwrite an existing proposal file."""


def safe_proposal_id(value: object) -> str:
    """Validate and return a safe proposal identifier.

    Uses ``re.fullmatch`` so trailing newlines are rejected.
    """

    if not isinstance(value, str) or not _PROPOSAL_ID_RE.fullmatch(value):
        raise ValidateInputError("invalid_proposal_id")
    return value


def _schema_path():
    return files("octopus_kb_compound").joinpath("_schemas", "llm", "proposal.json")


def _response_schema_path():
    return files("octopus_kb_compound").joinpath("_schemas", "llm", "propose-response.json")


def _load_schema() -> dict[str, Any]:
    return json.loads(_schema_path().read_text(encoding="utf-8"))


def _load_response_schema() -> dict[str, Any]:
    return json.loads(_response_schema_path().read_text(encoding="utf-8"))


def _build_validator(schema: dict[str, Any], *, check_formats: bool = False) -> jsonschema.Draft202012Validator:
    if check_formats:
        # Ensure registered format checkers (date-time, uri) from schema.py are loaded.
        import octopus_kb_compound.schema  # noqa: F401

        return jsonschema.Draft202012Validator(
            schema, format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER
        )
    return jsonschema.Draft202012Validator(schema)


def validate_proposal_dict(data: dict[str, Any], *, check_formats: bool = False) -> list[str]:
    """Return JSON Schema validation error messages for a proposal dictionary."""

    validator = _build_validator(_load_schema(), check_formats=check_formats)
    errors = sorted(validator.iter_errors(data), key=lambda error: list(error.path))
    messages = [error.message for error in errors]
    if isinstance(data, dict) and isinstance(data.get("id"), str):
        try:
            safe_proposal_id(data["id"])
        except ValidateInputError:
            if not any(list(error.path) == ["id"] for error in errors):
                messages.insert(0, "id is not a valid proposal identifier")
    return messages


def _json_pointer(parts) -> str:
    items = list(parts)
    if not items:
        return ""
    from octopus_kb_compound.controls import safe_diag

    escaped = [
        safe_diag(part, limit=128).replace("~", "~0").replace("/", "~1")
        for part in items
    ]
    return "/" + "/".join(escaped)


def validate_proposal_error_paths(data: Any, *, check_formats: bool = False) -> list[str]:
    """Return deduplicated RFC 6901 JSON pointers for schema errors (paths only, never values)."""
    if not isinstance(data, dict):
        return [""]
    validator = _build_validator(_load_schema(), check_formats=check_formats)
    pointers: list[str] = []
    seen: set[str] = set()
    for error in sorted(validator.iter_errors(data), key=lambda err: [str(p) for p in err.absolute_path]):
        ptr = _json_pointer(error.absolute_path)
        if ptr not in seen:
            seen.add(ptr)
            pointers.append(ptr)
    if isinstance(data.get("id"), str):
        try:
            safe_proposal_id(data["id"])
        except ValidateInputError:
            if "/id" not in seen:
                pointers.insert(0, "/id")
    return pointers


def validate_propose_response_error_paths(data: Any) -> list[str]:
    """Return deduplicated RFC 6901 JSON pointers for propose-response schema errors."""
    if not isinstance(data, dict):
        return [""]
    validator = _build_validator(_load_response_schema(), check_formats=False)
    pointers: list[str] = []
    seen: set[str] = set()
    for error in sorted(validator.iter_errors(data), key=lambda err: [str(p) for p in err.absolute_path]):
        ptr = _json_pointer(error.absolute_path)
        if ptr not in seen:
            seen.add(ptr)
            pointers.append(ptr)
    return pointers


def proposal_id_from_key(interpretation_key: str) -> str:
    """Identity is the interpretation key. A model-supplied id is not used."""

    try:
        return safe_proposal_id(interpretation_key)
    except ValidateInputError as exc:
        raise ValueError("proposal id source is not a safe interpretation key") from exc


def proposal_bytes(proposal: dict[str, Any]) -> bytes:
    """Canonical on-disk bytes for a proposal body."""

    return (json.dumps(proposal, indent=2, sort_keys=True) + "\n").encode("utf-8")


def save_proposal(proposal: dict[str, Any], vault_root: Path | str) -> Path:
    """Atomically write an append-only proposal file under `.octopus-kb/proposals/`.

    An identical stored body is returned as-is. A different body under the
    same id is a collision and is never overwritten.
    """

    proposal_id = safe_proposal_id(proposal.get("id"))

    from octopus_kb_compound.resolver import fsync_dir, require_control_dir

    root = Path(vault_root)
    proposal_dir = require_control_dir(root, "proposals", create=True, sync_parent=True)
    target = proposal_dir / f"{proposal_id}.json"
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        st = None
    if st is not None and (stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode)):
        raise ValidateInputError(
            f"control_tree_unsafe:.octopus-kb/proposals/{proposal_id}.json "
            f"(control_dir_symlink:.octopus-kb/proposals/{proposal_id}.json)"
        )
    payload = proposal_bytes(proposal)
    if _identical_or_collision(target, payload, proposal_id):
        return target

    errors = validate_proposal_dict(proposal, check_formats=True)
    if errors:
        raise ValidateInputError(f"invalid_proposal: {errors[0]}")

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{proposal_id}.",
        suffix=".tmp",
        dir=proposal_dir,
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if _identical_or_collision(target, payload, proposal_id):
            tmp_path.unlink(missing_ok=True)
            return target
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    fsync_dir(proposal_dir)

    return target


def _identical_or_collision(target: Path, payload: bytes, proposal_id: str) -> bool:
    """Return True when the stored file is already this body."""

    if not target.exists():
        return False
    if target.read_bytes() == payload:
        return True
    raise ProposalCollisionError(f"proposal id already exists: {proposal_id}")


def load_proposal(path: Path | str) -> dict[str, Any]:
    """Load a proposal JSON file."""

    return json.loads(Path(path).read_text(encoding="utf-8"))
