"""Audit state transitions for staged proposal apply.

Audit entries are attempt-numbered records (`<id>.a<N>.json`). Legacy
`<timestamp>-<id>.json` records count as attempt 1. Recovery preserves an entry
by rewriting `pending` to `rolled_back` (or `rolled_back_with_conflicts`), and a
cleanly rolled-back proposal may be retried as attempt `N + 1`.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shlex
import stat
import tempfile
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from octopus_kb_compound.proposals import ValidateInputError, ValidateRuntimeError, safe_proposal_id
from octopus_kb_compound.resolver import fsync_dir, normalize_rel_path, require_control_dir


_NUMBERED_AUDIT_RE = re.compile(r"^([A-Za-z0-9_-]{1,128})\.a([1-9][0-9]*)\.[jJ][sS][oO][nN]$")
_LEGACY_AUDIT_RE = re.compile(r"^(\d{14})-([A-Za-z0-9_-]{1,128})\.[jJ][sS][oO][nN]$")
_ATTEMPT_TXN_DIR_RE = re.compile(r"^([A-Za-z0-9_-]{1,128})\.a([1-9][0-9]*)$")
_ATTEMPT_TXN_DIR_CI_RE = re.compile(r"^([A-Za-z0-9_-]{1,128})\.[aA]([1-9][0-9]*)$")
_OS_METADATA_FILENAMES_CF = frozenset({".ds_store", "thumbs.db", "desktop.ini"})
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_VALID_AUDIT_STATUSES = frozenset(
    {"pending", "applied", "rolled_back", "rolled_back_with_conflicts"}
)


_HARDLINK_FALLBACK_ERRNOS = frozenset(
    code
    for code in (
        errno.EPERM,
        errno.ENOTSUP,
        getattr(errno, "EOPNOTSUPP", errno.ENOTSUP),
        errno.EXDEV,
    )
)


def format_recover_cmd(vault: Path | str, proposal_id: str) -> str:
    """Return a shell-safe ``octopus-kb recover`` command for ``vault`` and ``proposal_id``."""
    return f"octopus-kb recover --vault {shlex.quote(str(vault))} -- {shlex.quote(proposal_id)}"


def is_legacy_filename(audit_path: Path | str) -> bool:
    """Return True iff ``audit_path`` has a legacy ``<14-digit-timestamp>-<id>.json`` name."""
    return bool(_LEGACY_AUDIT_RE.fullmatch(Path(audit_path).name))


def txn_dir_name(proposal_id: str, attempt: int) -> str:
    """Return the attempt-scoped transaction folder name ``<id>.a<N>``."""
    proposal_id = safe_proposal_id(proposal_id)
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
        raise ValidateInputError(f"invalid_attempt:{attempt!r}")
    return f"{proposal_id}.a{attempt}"


def parse_txn_dir_name(name: str) -> tuple[str, str, int | None]:
    """Classify a ``.octopus-kb/txn/<name>`` directory name.

    Returns ``("attempt", proposal_id, attempt_num)`` for ``<id>.a<N>``,
    ``("attempt_casefold", proposal_id, attempt_num)`` for ``<id>.A<N>``,
    ``("legacy", proposal_id, None)`` for a valid bare ``<id>``, or
    ``("unknown", name, None)`` for any other directory name.
    """
    match = _ATTEMPT_TXN_DIR_RE.fullmatch(name)
    if match is not None:
        return "attempt", match.group(1), int(match.group(2))
    ci_match = _ATTEMPT_TXN_DIR_CI_RE.fullmatch(name)
    if ci_match is not None:
        return "attempt_casefold", ci_match.group(1), int(ci_match.group(2))
    try:
        safe_proposal_id(name)
    except ValidateInputError:
        return "unknown", name, None
    return "legacy", name, None


def is_valid_txn_folder_name(name: str, *, allow_attempt: bool = True) -> bool:
    """Return True iff ``name`` is a safe txn folder name (``<id>.a<N>`` or legacy ``<id>``)."""
    kind, _, _ = parse_txn_dir_name(name)
    if kind == "legacy":
        return True
    return allow_attempt and kind == "attempt"


def is_os_metadata_file(name: str, st_mode: int) -> bool:
    """Return True iff an entry directly under ``txn/`` is a known OS metadata regular file."""
    if not stat.S_ISREG(st_mode):
        return False
    return name.casefold() in _OS_METADATA_FILENAMES_CF or name.startswith("._")


def unexpected_txn_entry_error(name: str) -> ValidateInputError:
    """Return a clear error for an unexpected non-directory entry directly under ``txn/``."""
    return ValidateInputError(
        f"unexpected_txn_entry:{name} "
        f"(unexpected non-directory entry .octopus-kb/txn/{name}; inspect and remove it before retrying)"
    )


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and bool(_SHA256_RE.fullmatch(value))


def has_valid_file_hashes(
    raw_hashes: object,
    modified: list[str],
    created: list[str],
) -> bool:
    """Return True iff ``raw_hashes`` accurately covers ``modified`` and ``created``."""
    if not isinstance(raw_hashes, dict):
        return False
    expected_keys = set(modified) | set(created)
    if set(raw_hashes.keys()) != expected_keys:
        return False
    for rel_path in modified:
        info = raw_hashes.get(rel_path)
        if not isinstance(info, dict):
            return False
        if not _is_sha256(info.get("before_sha256")) or not _is_sha256(info.get("after_sha256")):
            return False
    for rel_path in created:
        info = raw_hashes.get(rel_path)
        if not isinstance(info, dict):
            return False
        if info.get("before_sha256") is not None or not _is_sha256(info.get("after_sha256")):
            return False
    return True


def _validate_path_list(value: object) -> list[str] | None:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return None
    return value


def has_valid_conflicts(
    raw_conflicts: object,
    modified: list[str],
    created: list[str],
) -> bool:
    """Return True iff ``raw_conflicts`` is a non-empty list of valid conflict entries."""
    if not isinstance(raw_conflicts, list) or not raw_conflicts:
        return False
    allowed_paths: set[str] = set()
    for p in (*modified, *created):
        allowed_paths.add(p)
        try:
            allowed_paths.add(normalize_rel_path(p))
        except ValueError:
            pass
    for item in raw_conflicts:
        if not isinstance(item, dict):
            return False
        path = item.get("path")
        reason = item.get("reason")
        if not isinstance(path, str) or not path or not isinstance(reason, str) or not reason:
            return False
        if path in allowed_paths:
            continue
        try:
            norm = normalize_rel_path(path)
        except ValueError:
            return False
        if norm not in allowed_paths:
            return False
    return True


def _validate_audit_record(path: Path, data: dict[str, Any]) -> tuple[str, int, bool, str]:
    """Validate audit filename and required structure; return ``(proposal_id, attempt, is_legacy, status)``."""
    filename = path.name
    numbered = _NUMBERED_AUDIT_RE.fullmatch(filename)
    legacy = _LEGACY_AUDIT_RE.fullmatch(filename) if numbered is None else None
    if numbered is None and legacy is None:
        raise ValidateRuntimeError(f"audit_malformed:{filename}")

    status = data.get("status")
    if not isinstance(status, str) or status not in _VALID_AUDIT_STATUSES:
        raise ValidateRuntimeError(f"audit_malformed:{filename}")

    raw_id = data.get("proposal_id")
    try:
        record_id = safe_proposal_id(raw_id)
    except ValidateInputError as exc:
        raise ValidateRuntimeError(f"audit_malformed:{filename}") from exc

    created = _validate_path_list(data.get("created"))
    modified = _validate_path_list(data.get("modified"))
    if created is None or modified is None:
        raise ValidateRuntimeError(f"audit_malformed:{filename}")
    if "cleanup_pending" in data and not isinstance(data["cleanup_pending"], bool):
        raise ValidateRuntimeError(f"audit_malformed:{filename}")
    if status == "rolled_back_with_conflicts" and not has_valid_conflicts(
        data.get("conflicts"), modified, created
    ):
        raise ValidateRuntimeError(f"audit_malformed:{filename}")

    if numbered is not None:
        filename_id = numbered.group(1)
        filename_attempt = int(numbered.group(2))
        if record_id != filename_id:
            raise ValidateRuntimeError(f"audit_malformed:{filename}")
        raw_attempt = data.get("attempt")
        if isinstance(raw_attempt, bool) or not isinstance(raw_attempt, int) or raw_attempt != filename_attempt:
            raise ValidateRuntimeError(f"audit_malformed:{filename}")
        if "file_hashes" not in data or not has_valid_file_hashes(data.get("file_hashes"), modified, created):
            raise ValidateRuntimeError(f"audit_malformed:{filename}")
        return record_id, raw_attempt, False, status

    assert legacy is not None
    filename_id = legacy.group(2)
    if record_id != filename_id:
        raise ValidateRuntimeError(f"audit_malformed:{filename}")
    raw_attempt = data.get("attempt")
    if raw_attempt is not None:
        if isinstance(raw_attempt, bool) or not isinstance(raw_attempt, int) or raw_attempt != 1:
            raise ValidateRuntimeError(f"audit_malformed:{filename}")
    if "file_hashes" in data and not has_valid_file_hashes(data.get("file_hashes"), modified, created):
        raise ValidateRuntimeError(f"audit_malformed:{filename}")
    return record_id, 1, True, status


def entry_attempt(audit_path: Path | str) -> int:
    path = Path(audit_path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidateRuntimeError(f"audit_unreadable:{path.name}") from exc
    if not isinstance(data, dict):
        raise ValidateRuntimeError(f"audit_unreadable:{path.name}")
    _, attempt_num, _, _ = _validate_audit_record(path, data)
    return attempt_num


def _scan_audit_dir(
    vault: Path | str,
) -> list[tuple[Path, str, int, bool, dict[str, Any]]]:
    """Scan and validate every audit JSON file in ``.octopus-kb/audit`` via ``os.scandir``."""
    audit_dir = require_control_dir(Path(vault), "audit", create=False)
    try:
        scanner = os.scandir(audit_dir)
    except FileNotFoundError:
        return []
    with scanner as it:
        dir_entries = sorted(it, key=lambda item: item.name)

    seen_names_cf: dict[str, str] = {}
    records: list[tuple[Path, str, int, bool, dict[str, Any]]] = []
    for entry in dir_entries:
        name = entry.name
        if not name.casefold().endswith(".json"):
            continue
        name_cf = name.casefold()
        if name_cf in seen_names_cf:
            raise ValidateInputError("proposal_id_casefold_collision")
        seen_names_cf[name_cf] = name

        path = Path(entry.path)
        try:
            st = os.lstat(path)
        except OSError as exc:
            raise ValidateRuntimeError(f"audit_unreadable:{name}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise ValidateInputError(
                f"control_tree_unsafe:.octopus-kb/audit/{name} "
                f"(control_dir_symlink:.octopus-kb/audit/{name})"
            )
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValidateRuntimeError(f"audit_unreadable:{name}") from exc
        if not isinstance(data, dict):
            raise ValidateRuntimeError(f"audit_unreadable:{name}")
        record_id, attempt_num, is_legacy, _ = _validate_audit_record(path, data)
        records.append((path, record_id, attempt_num, is_legacy, data))
    return records


def _validate_proposal_history(
    proposal_id: str,
    attempts: dict[int, tuple[Path, str, bool]],
) -> Path:
    pending_attempts = [att for att, (_, st, _) in attempts.items() if st == "pending"]
    applied_attempts = [att for att, (_, st, _) in attempts.items() if st == "applied"]
    if len(pending_attempts) > 1 or len(applied_attempts) > 1:
        raise ValidateRuntimeError(f"audit_history_conflict:{proposal_id}")
    if pending_attempts and applied_attempts:
        raise ValidateRuntimeError(f"audit_history_conflict:{proposal_id}")
    if applied_attempts and max(attempts) > applied_attempts[0]:
        raise ValidateRuntimeError(f"audit_history_conflict:{proposal_id}")
    if pending_attempts:
        return attempts[pending_attempts[0]][0]
    cleanup_attempts = [att for att, (_, _, cp) in attempts.items() if cp]
    if cleanup_attempts:
        return attempts[min(cleanup_attempts)][0]
    return attempts[max(attempts)][0]


def proposal_audit_attempts(
    vault: Path | str,
    proposal_id: str,
) -> dict[int, tuple[Path, dict[str, Any]]]:
    """Return all validated audit attempts ``{attempt_num: (path, data)}`` for ``proposal_id``."""
    proposal_id = safe_proposal_id(proposal_id)
    records = _scan_audit_dir(vault)
    want_cf = proposal_id.casefold()
    matches: dict[int, tuple[Path, dict[str, Any]]] = {}
    history: dict[int, tuple[Path, str, bool]] = {}

    for path, record_id, attempt_num, _, data in records:
        if record_id.casefold() == want_cf:
            if record_id != proposal_id:
                raise ValidateInputError("proposal_id_casefold_collision")
            if attempt_num in matches:
                raise ValidateRuntimeError(f"audit_history_conflict:{proposal_id}")
            matches[attempt_num] = (path, data)
            history[attempt_num] = (path, str(data["status"]), bool(data.get("cleanup_pending", False)))

    if matches:
        _validate_proposal_history(proposal_id, history)
    return matches


def resolve_legacy_txn_owner(
    proposal_id: str,
    attempts: Mapping[int, tuple[Path, dict[str, Any]]],
) -> tuple[str, int | None]:
    """Single ownership decision for a legacy bare ``.octopus-kb/txn/<proposal_id>/`` folder.

    Returns:
      - ``("orphan", None)`` when no audit exists for ``proposal_id``.
      - ``("owned", attempt_num)`` when exactly one non-terminal (``pending`` or
        ``cleanup_pending``) audit exists and its ``staging_path`` is
        ``.octopus-kb/txn/<proposal_id>``.
      - ``("retained_conflict", latest_attempt)`` when no non-terminal audit exists
        and the latest audit is a completed ``rolled_back_with_conflicts`` whose
        ``staging_path`` is ``.octopus-kb/txn/<proposal_id>``.
      - ``("ambiguous", None)`` in all other cases.
    """
    if not attempts:
        return "orphan", None
    expected_staging = f".octopus-kb/txn/{proposal_id}"
    non_terminal = [
        (att, data)
        for att, (_, data) in sorted(attempts.items())
        if data.get("status") == "pending" or bool(data.get("cleanup_pending", False))
    ]
    if len(non_terminal) == 1:
        att, data = non_terminal[0]
        if data.get("staging_path") == expected_staging:
            return "owned", att
        return "ambiguous", None
    if non_terminal:
        return "ambiguous", None
    # Completed v0.6.1 rolled_back_with_conflicts deliberately retains its conflict backup in txn/<id>/.
    latest_att = max(attempts)
    _, latest_data = attempts[latest_att]
    if (
        latest_data.get("status") == "rolled_back_with_conflicts"
        and not bool(latest_data.get("cleanup_pending", False))
        and latest_data.get("staging_path") == expected_staging
    ):
        return "retained_conflict", latest_att
    return "ambiguous", None


def find_open_transaction(
    vault: Path | str,
    *,
    ignore_orphan_id: str | None = None,
    ignore_orphan_txn: str | None = None,
) -> dict[str, Any] | None:
    """Return the vault's open transaction (any ``pending`` or ``cleanup_pending`` attempt), if any."""
    records = _scan_audit_dir(vault)
    seen_ids_cf: dict[str, str] = {}
    by_proposal: dict[str, dict[int, tuple[Path, str, bool, dict[str, Any]]]] = {}
    open_records: list[tuple[int, str, int, Path, dict[str, Any]]] = []

    for path, record_id, attempt_num, _, data in records:
        rid_cf = record_id.casefold()
        prev_id = seen_ids_cf.get(rid_cf)
        if prev_id is not None and prev_id != record_id:
            raise ValidateInputError("proposal_id_casefold_collision")
        seen_ids_cf[rid_cf] = record_id

        attempts = by_proposal.setdefault(record_id, {})
        if attempt_num in attempts:
            raise ValidateRuntimeError(f"audit_history_conflict:{record_id}")
        status = str(data["status"])
        cleanup_pending = bool(data.get("cleanup_pending", False))
        attempts[attempt_num] = (path, status, cleanup_pending, data)

        if status == "pending" or cleanup_pending:
            priority = 0 if status == "pending" else 1
            open_records.append((priority, record_id, attempt_num, path, data))

    for pid, attempts in by_proposal.items():
        _validate_proposal_history(
            pid,
            {att: (p, st, cp) for att, (p, st, cp, _) in attempts.items()},
        )

    txn_dir = require_control_dir(Path(vault), "txn", create=False)
    try:
        txn_scanner = os.scandir(txn_dir)
    except FileNotFoundError:
        txn_entries = []
    else:
        with txn_scanner as it:
            txn_entries = sorted(it, key=lambda item: item.name)

    seen_txn_cf: dict[str, str] = {}
    seen_txn_base_cf: dict[str, str] = {}
    for entry in txn_entries:
        name = entry.name
        est = entry.stat(follow_symlinks=False)
        if stat.S_ISLNK(est.st_mode):
            raise ValidateInputError(
                f"control_tree_unsafe:.octopus-kb/txn/{name} "
                f"(control_dir_symlink:.octopus-kb/txn/{name})"
            )
        if not stat.S_ISDIR(est.st_mode):
            if is_os_metadata_file(name, est.st_mode):
                continue
            raise unexpected_txn_entry_error(name)
        name_cf = name.casefold()
        if name_cf in seen_txn_cf:
            raise ValidateInputError("proposal_id_casefold_collision")
        seen_txn_cf[name_cf] = name

        kind, base_id, att = parse_txn_dir_name(name)
        if kind in ("attempt", "attempt_casefold"):
            base_cf = base_id.casefold()
            prev_id = seen_ids_cf.get(base_cf)
            if prev_id is not None and prev_id != base_id:
                raise ValidateInputError("proposal_id_casefold_collision")
            prev_base = seen_txn_base_cf.get(base_cf)
            if prev_base is not None and prev_base != base_id:
                raise ValidateInputError("proposal_id_casefold_collision")
            seen_txn_base_cf[base_cf] = base_id
            if kind == "attempt_casefold":
                if base_cf in seen_ids_cf:
                    raise ValidateInputError("proposal_id_casefold_collision")
                if name != ignore_orphan_txn and name != ignore_orphan_id:
                    open_records.append(
                        (2, name, 0, Path(entry.path), {"status": "orphan", "cleanup_pending": True})
                    )
                continue
            assert att is not None
            audit_rec = by_proposal.get(base_id, {}).get(att)
            if audit_rec is None or audit_rec[3].get("staging_path") != f".octopus-kb/txn/{name}":
                if name != ignore_orphan_txn and name != ignore_orphan_id:
                    open_records.append(
                        (2, name, att, Path(entry.path), {"status": "orphan", "cleanup_pending": True})
                    )
            continue

        if kind == "legacy":
            base_cf = base_id.casefold()
            prev_id = seen_ids_cf.get(base_cf)
            if prev_id is not None and prev_id != base_id:
                raise ValidateInputError("proposal_id_casefold_collision")
            prev_base = seen_txn_base_cf.get(base_cf)
            if prev_base is not None and prev_base != base_id:
                raise ValidateInputError("proposal_id_casefold_collision")
            seen_txn_base_cf[base_cf] = base_id

            attempts_map = {
                att: (p, data) for att, (p, _, _, data) in by_proposal.get(base_id, {}).items()
            }
            decision, _ = resolve_legacy_txn_owner(base_id, attempts_map)
            if decision == "orphan":
                if name != ignore_orphan_txn and name != ignore_orphan_id:
                    open_records.append(
                        (2, name, 0, Path(entry.path), {"status": "orphan", "cleanup_pending": True})
                    )
                continue
            if decision in ("owned", "retained_conflict"):
                continue
            open_records.append(
                (-1, name, 0, Path(entry.path), {"status": "legacy_txn_ambiguous", "cleanup_pending": True})
            )
            continue

        # Unknown directory name under txn/
        prev_id = seen_ids_cf.get(name_cf)
        if prev_id is not None and prev_id != name:
            raise ValidateInputError("proposal_id_casefold_collision")
        if name != ignore_orphan_txn and name != ignore_orphan_id:
            open_records.append(
                (2, name, 0, Path(entry.path), {"status": "orphan", "cleanup_pending": True})
            )

    if not open_records:
        return None
    open_records.sort(key=lambda item: (item[0], item[1], item[2]))
    _, record_id, attempt_num, path, data = open_records[0]
    if data["status"] == "orphan":
        return {
            "proposal_id": record_id,
            "attempt": attempt_num or None,
            "status": "orphan",
            "cleanup_pending": True,
            "audit_path": None,
            "txn_path": f".octopus-kb/txn/{record_id}",
        }
    if data["status"] == "legacy_txn_ambiguous":
        return {
            "proposal_id": record_id,
            "attempt": None,
            "status": "legacy_txn_ambiguous",
            "cleanup_pending": True,
            "audit_path": None,
            "txn_path": f".octopus-kb/txn/{record_id}",
        }
    return {
        "proposal_id": record_id,
        "attempt": attempt_num,
        "status": str(data["status"]),
        "cleanup_pending": bool(data.get("cleanup_pending", False)),
        "audit_path": f".octopus-kb/audit/{path.name}",
    }


def find_entry(vault: Path | str, proposal_id: str) -> Path | None:
    """Return the active/latest audit entry for ``proposal_id``, failing closed on errors."""
    proposal_id = safe_proposal_id(proposal_id)
    records = _scan_audit_dir(vault)
    want_cf = proposal_id.casefold()
    matches: dict[int, tuple[Path, str, bool]] = {}

    for path, record_id, attempt_num, _, data in records:
        if record_id.casefold() == want_cf:
            if record_id != proposal_id:
                raise ValidateInputError("proposal_id_casefold_collision")
            if attempt_num in matches:
                raise ValidateRuntimeError(f"audit_history_conflict:{proposal_id}")
            matches[attempt_num] = (path, str(data["status"]), bool(data.get("cleanup_pending", False)))

    if not matches:
        return None
    return _validate_proposal_history(proposal_id, matches)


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
    audit_dir = require_control_dir(root, "audit", create=True, sync_parent=True)
    ignore_txn = txn_dir_name(proposal_id, attempt) if attempt is not None else None
    open_txn = find_open_transaction(root, ignore_orphan_txn=ignore_txn)
    if open_txn is not None:
        oid = open_txn["proposal_id"]
        if open_txn.get("status") == "orphan":
            raise ValidateInputError(f"orphan_transaction:{oid}")
        if open_txn.get("status") == "legacy_txn_ambiguous":
            raise ValidateInputError(f"legacy_txn_ambiguous:{oid}")
        raise ValidateInputError(
            f"vault_has_open_transaction:{oid} "
            f"(status={open_txn['status']}; run {format_recover_cmd(root, oid)} first)"
        )
    existing = find_entry(root, proposal_id)
    if existing is not None:
        existing_data = _read_entry(existing)
        if existing_data.get("status") != "rolled_back" or existing_data.get("cleanup_pending"):
            raise ValueError(f"audit entry already exists for proposal {proposal_id}")
        expected_attempt = entry_attempt(existing) + 1
    else:
        expected_attempt = 1

    if attempt is not None and attempt != expected_attempt:
        raise ValueError(
            f"unexpected attempt {attempt} for proposal {proposal_id}; expected {expected_attempt}"
        )
    attempt_num = expected_attempt

    now = _now_utc()
    entry: dict[str, Any] = {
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
        entry["created_inodes"] = dict(ledger.get("created_inodes") or {})
    target = audit_dir / f"{proposal_id}.a{attempt_num}.json"
    _exclusive_write_json(target, entry, proposal_id=proposal_id, attempt=attempt_num)
    return target


def record_created_inode(audit_path: Path | str, rel_path: str, st_dev: int, st_ino: int) -> None:
    """Persist positive create ownership ``(st_dev, st_ino)`` into the pending audit ledger."""
    path = Path(audit_path)
    entry = _read_entry(path)
    inodes = entry.get("created_inodes")
    if not isinstance(inodes, dict):
        inodes = {}
    inodes[rel_path] = {"st_dev": int(st_dev), "st_ino": int(st_ino)}
    entry["created_inodes"] = inodes
    _atomic_write_json(path, entry)


def mark_applied(
    audit_path: Path | str,
    vault_sha_after: str,
    *,
    cleanup_pending: bool = False,
) -> None:
    entry = _read_entry(audit_path)
    entry["status"] = "applied"
    entry["outcome"] = "applied"
    entry["applied_at"] = _now_utc().isoformat().replace("+00:00", "Z")
    entry["vault_sha_after"] = vault_sha_after
    if cleanup_pending:
        entry["cleanup_pending"] = True
    else:
        entry.pop("cleanup_pending", None)
    _atomic_write_json(Path(audit_path), entry)


def mark_rolled_back(
    audit_path: Path | str,
    *,
    cleanup_pending: bool = False,
) -> None:
    entry = _read_entry(audit_path)
    entry["status"] = "rolled_back"
    if cleanup_pending:
        entry["cleanup_pending"] = True
    else:
        entry.pop("cleanup_pending", None)
    _atomic_write_json(Path(audit_path), entry)


def mark_rolled_back_with_conflicts(
    audit_path: Path | str,
    conflicts: list[dict[str, str]],
    *,
    cleanup_pending: bool = False,
) -> None:
    entry = _read_entry(audit_path)
    entry["status"] = "rolled_back_with_conflicts"
    entry["conflicts"] = [dict(item) for item in conflicts]
    if cleanup_pending:
        entry["cleanup_pending"] = True
    else:
        entry.pop("cleanup_pending", None)
    _atomic_write_json(Path(audit_path), entry)


def mark_cleanup_done(audit_path: Path | str) -> None:
    entry = _read_entry(audit_path)
    entry.pop("cleanup_pending", None)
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
                try:
                    os.lstat(target)
                except FileNotFoundError:
                    pass
                else:
                    raise ValueError(
                        f"audit entry already exists for proposal {proposal_id} attempt {attempt}"
                    ) from exc
                os.rename(tmp_path, target)
            else:
                raise
    finally:
        tmp_path.unlink(missing_ok=True)
    fsync_dir(target.parent)


def _atomic_write_json(target: Path, data: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.stem}.",
        suffix=".tmp",
        dir=target.parent,
        text=True,
    )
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
    fsync_dir(target.parent)


def _now_utc() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)
