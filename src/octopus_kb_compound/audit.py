"""Audit state transitions for staged proposal apply.

Audit entries are attempt-numbered records (`<id>.a<N>.json`). Legacy
`<timestamp>-<id>.json` records count as attempt 1. Recovery preserves an entry
by rewriting `pending` to `rolled_back`, and a rolled-back proposal may be
retried as attempt `N + 1`.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from octopus_kb_compound.proposals import ValidateRuntimeError, safe_proposal_id


_HARDLINK_FALLBACK_ERRNOS = frozenset(
    code
    for code in (
        errno.EPERM,
        errno.ENOTSUP,
        getattr(errno, "EOPNOTSUPP", errno.ENOTSUP),
        errno.EXDEV,
    )
)


def _fsync_dir(directory: Path) -> None:
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _parse_attempt(data: dict[str, Any], filename: str) -> int:
    raw = data.get("attempt")
    if raw is None:
        return 1
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise ValidateRuntimeError(f"audit_unreadable:{filename}")
    return raw


def entry_attempt(audit_path: Path | str) -> int:
    path = Path(audit_path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidateRuntimeError(f"audit_unreadable:{path.name}") from exc
    if not isinstance(data, dict):
        raise ValidateRuntimeError(f"audit_unreadable:{path.name}")
    return _parse_attempt(data, path.name)


def find_entry(vault: Path | str, proposal_id: str) -> Path | None:
    """Return the latest audit entry (highest attempt) for `proposal_id`, if any.

    Unreadable or malformed JSON files in the audit directory fail closed with
    ``audit_unreadable:<filename>``.
    """

    proposal_id = safe_proposal_id(proposal_id)
    audit_dir = Path(vault) / ".octopus-kb" / "audit"
    if not audit_dir.exists():
        return None
    matches: dict[int, Path] = {}
    for path in sorted(audit_dir.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValidateRuntimeError(f"audit_unreadable:{path.name}") from exc
        if not isinstance(data, dict):
            raise ValidateRuntimeError(f"audit_unreadable:{path.name}")
        if data.get("proposal_id") == proposal_id:
            attempt_num = _parse_attempt(data, path.name)
            if attempt_num in matches:
                raise ValueError(
                    f"multiple audit entries found for proposal {proposal_id} attempt {attempt_num}"
                )
            matches[attempt_num] = path
    if not matches:
        return None
    highest = max(matches)
    return matches[highest]


def write_pending(
    vault: Path | str,
    proposal_id: str,
    ledger: dict[str, Any],
    source: dict[str, Any],
    *,
    override: dict[str, list[str]] | None = None,
    authority: dict[str, Any] | None = None,
    attempt: int | None = None,
) -> Path:
    """Create a pending audit entry before the commit phase starts."""

    proposal_id = safe_proposal_id(proposal_id)
    root = Path(vault)
    audit_dir = root / ".octopus-kb" / "audit"
    audit_dir.mkdir(parents=True, exist_ok=True)
    existing = find_entry(root, proposal_id)
    if existing is not None:
        existing_data = _read_entry(existing)
        if existing_data.get("status") != "rolled_back":
            raise ValueError(f"audit entry already exists for proposal {proposal_id}")
        expected_attempt = _parse_attempt(existing_data, existing.name) + 1
    else:
        expected_attempt = 1

    if attempt is not None and attempt != expected_attempt:
        raise ValueError(
            f"unexpected attempt {attempt} for proposal {proposal_id}; expected {expected_attempt}"
        )
    attempt_num = expected_attempt

    now = _now_utc()
    entry = {
        "proposal_id": proposal_id,
        "attempt": attempt_num,
        "status": "pending",
        "created_at": now.isoformat().replace("+00:00", "Z"),
        "source": dict(source),
        "applied_pages": sorted(set(ledger["created"]) | set(ledger["modified"])),
        "created": list(ledger["created"]),
        "modified": list(ledger["modified"]),
        "staging_path": str(ledger["staging_path"]),
        "override": override,
        "applied_at": None,
        "vault_sha_after": None,
        "authority": authority,
        "outcome": None,
    }
    if "file_hashes" in ledger:
        entry["file_hashes"] = {
            rel_path: {
                "before_sha256": info.get("before_sha256"),
                "after_sha256": info.get("after_sha256"),
            }
            for rel_path, info in ledger["file_hashes"].items()
        }
    target = audit_dir / f"{proposal_id}.a{attempt_num}.json"
    _exclusive_write_json(target, entry, proposal_id=proposal_id, attempt=attempt_num)
    return target


def mark_applied(audit_path: Path | str, vault_sha_after: str) -> None:
    entry = _read_entry(audit_path)
    entry["status"] = "applied"
    entry["outcome"] = "applied"
    entry["applied_at"] = _now_utc().isoformat().replace("+00:00", "Z")
    entry["vault_sha_after"] = vault_sha_after
    _atomic_write_json(Path(audit_path), entry)


def mark_rolled_back(audit_path: Path | str) -> None:
    entry = _read_entry(audit_path)
    entry["status"] = "rolled_back"
    _atomic_write_json(Path(audit_path), entry)


def vault_markdown_sha(vault: Path | str) -> str:
    """Return a stable SHA over non-hidden markdown files in the vault."""

    root = Path(vault)
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*.md")):
        rel = path.relative_to(root)
        if any(part.startswith(".") for part in rel.parts):
            continue
        digest.update(rel.as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _read_entry(path: Path | str) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _exclusive_write_json(
    target: Path,
    data: dict[str, Any],
    *,
    proposal_id: str,
    attempt: int,
) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.stem}.",
        suffix=".tmp",
        dir=target.parent,
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(tmp_path, target)
        except FileExistsError as exc:
            raise ValueError(
                f"audit entry already exists for proposal {proposal_id} attempt {attempt}"
            ) from exc
        except OSError as exc:
            if exc.errno in _HARDLINK_FALLBACK_ERRNOS:
                _exclusive_open_write(target, payload, proposal_id=proposal_id, attempt=attempt)
            else:
                raise
    finally:
        tmp_path.unlink(missing_ok=True)
    _fsync_dir(target.parent)


def _exclusive_open_write(
    target: Path,
    payload: bytes,
    *,
    proposal_id: str,
    attempt: int,
) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(target, flags, 0o666)
    except FileExistsError as exc:
        raise ValueError(
            f"audit entry already exists for proposal {proposal_id} attempt {attempt}"
        ) from exc
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        target.unlink(missing_ok=True)
        raise


def _atomic_write_json(target: Path, data: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.stem}.", suffix=".tmp", dir=target.parent, text=True)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    _fsync_dir(target.parent)


def _now_utc() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)
