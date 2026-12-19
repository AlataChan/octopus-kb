"""Transaction locking, guarded page primitives, staged commit, and per-path crash recovery."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import secrets
import shutil
import stat
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterator, Mapping

from octopus_kb_compound import audit
from octopus_kb_compound.adapters.base import PreparedWrite
from octopus_kb_compound.adapters.obsidian.store import (
    FrontmatterNotRoundTrippableError,
    ObsidianStore,
    _HARDLINK_FALLBACK_ERRNOS,
    _destination_exists,
    _exclusive_create_bytes,
)
from octopus_kb_compound.ckr.operations import CanonicalOp
from octopus_kb_compound.lineage import record_apply
from octopus_kb_compound.proposals import (
    ValidateInputError,
    ValidateRuntimeError,
)
from octopus_kb_compound.resolver import (
    ApplyLogIOError,
    VaultRootError,
    atomic_write_bytes,
    check_casefold_dir_collision,
    check_control_tree,
    contained_destination,
    find_inconsistent_dir_case,
    fsync_dir,
    fsync_regular_file,
    is_canonical_rel_path,
    normalize_rel_path,
    read_apply_log,
    require_control_dir,
    require_safe_inplace_leaf,
    stat_stamp,
)


_LEGACY_UNCHECKED = object()


@dataclass(frozen=True, slots=True)
class MutationOutcome:
    """Result of a guarded page mutation (replace/create or unlink)."""

    ok: bool
    reason: str | None = None
    dev_ino: tuple[int, int] | None = None
    skipped: bool = False
    actual_sha: str | None = None


_AUDIT_STATUS_MAP: dict[str, str] = {
    "pending": "pending",
    "applied": "already_applied",
    "rolled_back": "already_rolled_back",
    "rolled_back_with_conflicts": "rolled_back_with_conflicts",
}


@dataclass
class ApplyResult:
    status: str
    verdict: str | None = None
    rule_results: list[dict[str, str]] = field(default_factory=list)
    audit_path: str | None = None
    message: str | None = None
    conflicts: list[dict[str, str]] = field(default_factory=list)
    cleanup_pending: bool = False
    open_transaction: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"status": self.status}
        if self.verdict is not None:
            data["verdict"] = self.verdict
        if self.rule_results:
            data["rule_results"] = self.rule_results
        if self.audit_path is not None:
            data["audit_path"] = self.audit_path
        if self.message is not None:
            data["message"] = self.message
        if self.conflicts:
            data["conflicts"] = self.conflicts
        if self.cleanup_pending:
            data["cleanup_pending"] = True
        if self.open_transaction is not None:
            data["open_transaction"] = self.open_transaction
        return data


def audit_status_result(
    root: Path,
    audit_path: Path,
    entry: dict[str, Any],
    *,
    cleanup_pending: bool | None = None,
    open_transaction: dict[str, Any] | None = None,
) -> ApplyResult:
    """Single status mapping from an audit record across CLI, library, inbox, and MCP."""
    raw_status = str(entry.get("status"))
    mapped = _AUDIT_STATUS_MAP.get(raw_status)
    if mapped is None:
        raise ValidateRuntimeError(f"audit_malformed:{audit_path.name}")
    conflicts = [c for c in (entry.get("conflicts") or []) if isinstance(c, dict)]
    pending_flag = bool(entry.get("cleanup_pending")) if cleanup_pending is None else cleanup_pending
    return ApplyResult(
        status=mapped,
        audit_path=_rel(audit_path, root),
        conflicts=conflicts,
        cleanup_pending=pending_flag,
        open_transaction=open_transaction,
    )


_RECOVERY_GUIDE = "docs/recovery.md"


def _find_legacy_quarantine_paths(root: Path, proposal_id: str) -> list[str]:
    """Return sorted relative paths of positive-numbered ``.octopus-kb/legacy-quarantine/<id>.<n>`` directories."""
    quarantine_root = require_control_dir(root, "legacy-quarantine", create=False)
    try:
        scanner = os.scandir(quarantine_root)
    except FileNotFoundError:
        return []
    prefix_cf = f"{proposal_id}.".casefold()
    matches: list[tuple[int, str]] = []
    with scanner as it:
        for entry in it:
            name = entry.name
            if not name.casefold().startswith(prefix_cf):
                continue
            suffix = name[len(proposal_id) + 1 :]
            if not (suffix.isascii() and suffix.isdigit()) or suffix.startswith("0"):
                continue
            try:
                est = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(est.st_mode) or not stat.S_ISDIR(est.st_mode):
                continue
            matches.append((int(suffix), name))
    matches.sort()
    return [f".octopus-kb/legacy-quarantine/{name}" for _, name in matches]


def _quarantine_hint(root: Path, proposal_id: str | None) -> str:
    if not proposal_id:
        return ""
    quarantined = _find_legacy_quarantine_paths(root, proposal_id)
    if not quarantined:
        return ""
    return f"; candidate quarantined legacy directories exist at {', '.join(quarantined)}"


def _annotate_missing_backup_quarantine(
    root: Path,
    backup: Path,
    proposal_id: str,
    refusal: str,
) -> str:
    prefix = "recovery_refused:"
    suffix = ":backup_missing_or_corrupt"
    if not (refusal.startswith(prefix) and refusal.endswith(suffix)):
        return refusal
    rel_path = refusal[len(prefix) : -len(suffix)]
    try:
        os.lstat(backup / rel_path)
    except FileNotFoundError:
        pass
    else:
        return refusal
    quarantined = _find_legacy_quarantine_paths(root, proposal_id)
    if not quarantined:
        return refusal
    return (
        f"{refusal} (candidate quarantined legacy directories exist at {', '.join(quarantined)}; "
        f"see {_RECOVERY_GUIDE})"
    )


def _orphan_txn_error(root: Path, txn_name: str) -> ValidateInputError:
    return ValidateInputError(
        f"orphan_transaction:{txn_name} "
        f"(unexplained .octopus-kb/txn/{txn_name} without matching audit record in {root}; "
        f"inspect backup/new evidence before restoring its audit record or archiving it manually; "
        f"see {_RECOVERY_GUIDE})"
    )


def _legacy_txn_ambiguous_error(root: Path, proposal_id: str) -> ValidateInputError:
    q_hint = _quarantine_hint(root, proposal_id)
    return ValidateInputError(
        f"legacy_txn_ambiguous:{proposal_id} "
        f"(legacy .octopus-kb/txn/{proposal_id} cannot be uniquely matched to a single "
        f"non-terminal audit record in {root}{q_hint}; see {_RECOVERY_GUIDE})"
    )


def _legacy_txn_ownership_unproven_error(root: Path, proposal_id: str, detail: str) -> ValidateInputError:
    q_hint = _quarantine_hint(root, proposal_id)
    return ValidateInputError(
        f"legacy_txn_ownership_unproven:{proposal_id} "
        f"({detail}; legacy .octopus-kb/txn/{proposal_id} ownership is unproven in {root}"
        f"{q_hint}; see {_RECOVERY_GUIDE})"
    )


def _legacy_txn_evidence_missing_error(root: Path, proposal_id: str) -> ValidateInputError:
    q_hint = _quarantine_hint(root, proposal_id)
    return ValidateInputError(
        f"legacy_txn_evidence_missing:{proposal_id} "
        f"(missing .octopus-kb/txn/{proposal_id} for pending legacy audit in {root}"
        f"{q_hint}; see {_RECOVERY_GUIDE})"
    )


def _txn_superseded_error(
    root: Path,
    proposal_id: str,
    attempt: int,
    *,
    is_legacy: bool,
    detail: str | None = None,
) -> ValidateInputError:
    code = "legacy_txn_superseded" if is_legacy else "txn_superseded"
    q_hint = _quarantine_hint(root, proposal_id)
    reason = (
        detail
        if detail is not None
        else f"apply-log.jsonl already records {proposal_id} attempt {attempt} as applied in {root}"
    )
    return ValidateInputError(
        f"{code}:{proposal_id}@a{attempt} "
        f"({reason}; let replicas finish syncing, then recover again{q_hint}; see {_RECOVERY_GUIDE})"
    )


def _validate_log_row_attempt(item: dict[str, Any], proposal_id: str) -> int | None:
    """Validate ``attempt`` on a matching apply-log row.

    An absent ``attempt`` field stays compatible with historical logs (returns ``None``).
    A present field that is not a positive integer refuses with ``apply_log_invalid_attempt:<id>``.
    """
    if "attempt" not in item:
        return None
    raw_att = item["attempt"]
    if isinstance(raw_att, bool) or not isinstance(raw_att, int) or raw_att <= 0:
        raise ValidateRuntimeError(
            f"apply_log_invalid_attempt:{proposal_id} "
            f"(invalid attempt value in .octopus-kb/apply-log.jsonl; see {_RECOVERY_GUIDE})"
        )
    return raw_att


def _require_log_consistent(
    vault: Path,
    proposal_id: str,
    audit: Mapping[str, Any],
    *,
    attempts_map: Mapping[int, tuple[Path, dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """Shared apply-log consistency check run first in every recovery branch.

    (a) Reads ``.octopus-kb/apply-log.jsonl`` via the shared byte-level reader.
    (b) Validates EVERY row whose ``proposal_id`` matches regardless of row order or
        outcome: any present ``attempt`` that is not a positive integer refuses with
        ``apply_log_invalid_attempt:<id>`` (absent ``attempt`` and unrelated rows stay
        compatible).
    (c) For a ``pending`` audit of attempt ``N``, refuses with
        ``txn_superseded:<id>@a<M>`` (or ``legacy_txn_superseded:<id>@a<M>`` for
        legacy bare ``txn/<id>`` / ``staging/<id>`` layouts) if a valid ``applied``
        log row has attempt ``M >= N`` or a later closed audit attempt ``M > N`` is
        already visible.
    """
    try:
        records = read_apply_log(vault)
    except ValidateRuntimeError as exc:
        if str(exc) == "apply_log_torn":
            raise ValidateRuntimeError(
                f"apply_log_torn (see {_RECOVERY_GUIDE})"
            ) from exc
        raise

    status = audit.get("status")
    raw_attempt = audit.get("attempt")
    if raw_attempt is None:
        attempt_num = 1
    elif isinstance(raw_attempt, bool) or not isinstance(raw_attempt, int) or raw_attempt <= 0:
        raise ValidateRuntimeError(f"audit_malformed:{proposal_id}")
    else:
        attempt_num = raw_attempt

    staging_path = audit.get("staging_path")
    is_legacy = staging_path in (
        f".octopus-kb/txn/{proposal_id}",
        f".octopus-kb/staging/{proposal_id}",
    )

    superseding_log: int | None = None
    for item in records:
        if item.get("proposal_id") != proposal_id:
            continue
        validated_att = _validate_log_row_attempt(item, proposal_id)
        if status == "pending" and item.get("outcome") == "applied":
            logged_att = 1 if validated_att is None else validated_att
            if logged_att >= attempt_num and (
                superseding_log is None or logged_att > superseding_log
            ):
                superseding_log = logged_att

    if status == "pending":
        later_closed_att: int | None = None
        later_closed_status: str | None = None
        if attempts_map is not None:
            for att, (_, data) in sorted(attempts_map.items()):
                if att <= attempt_num:
                    continue
                att_status = data.get("status")
                if (
                    att_status in ("applied", "rolled_back", "rolled_back_with_conflicts")
                    and not bool(data.get("cleanup_pending", False))
                ):
                    later_closed_att = att
                    later_closed_status = str(att_status)

        if later_closed_att is not None and (
            superseding_log is None or later_closed_att >= superseding_log
        ):
            raise _txn_superseded_error(
                vault,
                proposal_id,
                later_closed_att,
                is_legacy=is_legacy,
                detail=(
                    f"later attempt {later_closed_att} for {proposal_id} is already visible "
                    f"and closed ({later_closed_status}) in {vault}"
                ),
            )
        if superseding_log is not None:
            raise _txn_superseded_error(
                vault,
                proposal_id,
                superseding_log,
                is_legacy=is_legacy,
            )

    return records


def _fsync_legacy_quarantine_parents(root: Path) -> None:
    """Fsync ``.octopus-kb/legacy-quarantine/`` and ``.octopus-kb/txn/`` when present."""
    for name in ("legacy-quarantine", "txn"):
        parent = require_control_dir(root, name, create=False)
        try:
            st = os.lstat(parent)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            suffix = f"; see {_RECOVERY_GUIDE}" if name == "legacy-quarantine" else ""
            raise ValidateInputError(
                f"control_tree_unsafe:.octopus-kb/{name} "
                f"(control_dir_symlink:.octopus-kb/{name}{suffix})"
            )
        fsync_dir(parent)


def _quarantine_legacy_txn_dir(root: Path, txn_dir: Path, proposal_id: str) -> Path | None:
    """Atomically rename legacy bare ``txn/<id>/`` into ``.octopus-kb/legacy-quarantine/<id>.<n>/``."""
    try:
        st = os.lstat(txn_dir)
    except FileNotFoundError:
        _fsync_legacy_quarantine_parents(root)
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ValidateInputError(
            f"control_tree_unsafe:.octopus-kb/txn/{proposal_id} "
            f"(control_dir_symlink:.octopus-kb/txn/{proposal_id})"
        )
    quarantine_root = require_control_dir(root, "legacy-quarantine", create=True, sync_parent=True)
    with os.scandir(quarantine_root) as it:
        existing_cf = {entry.name.casefold() for entry in it}
    n = 1
    while True:
        candidate_name = f"{proposal_id}.{n}"
        if candidate_name.casefold() not in existing_cf:
            dest = quarantine_root / candidate_name
            try:
                os.lstat(dest)
            except FileNotFoundError:
                break
        n += 1
    os.rename(txn_dir, dest)
    _fsync_legacy_quarantine_parents(root)
    return dest


def _verify_legacy_rollback_reflected_on_disk(
    root: Path,
    proposal_id: str,
    entry: dict[str, Any],
    norm_modified: list[str],
    norm_created: list[str],
    raw_by_canonical: dict[str, str],
) -> None:
    """Refuse legacy rolled-back cleanup if live pages still reflect an active attempt."""
    raw_hashes = entry.get("file_hashes")
    created_inodes = entry.get("created_inodes")
    for rel_path in norm_modified:
        raw_key = raw_by_canonical.get(rel_path, rel_path)
        info = raw_hashes.get(raw_key) if isinstance(raw_hashes, dict) else None
        before_sha = info.get("before_sha256") if isinstance(info, dict) else None
        after_sha = info.get("after_sha256") if isinstance(info, dict) else None
        if not audit._is_sha256(after_sha):
            continue
        if audit._is_sha256(before_sha) and before_sha == after_sha:
            continue
        dest = root / rel_path
        read_res = _read_regular_nofollow(dest)
        if read_res is _UNSTABLE_READ:
            raise _legacy_txn_ownership_unproven_error(
                root, proposal_id, f"unstable_live_page:{rel_path}"
            )
        if read_res is None or read_res is _NON_REGULAR:
            continue
        _, cur_bytes = read_res
        if hashlib.sha256(cur_bytes).hexdigest() == after_sha:
            raise _legacy_txn_ownership_unproven_error(
                root, proposal_id, f"live_page_matches_after_hash:{rel_path}"
            )
    for rel_path in norm_created:
        raw_key = raw_by_canonical.get(rel_path, rel_path)
        info = raw_hashes.get(raw_key) if isinstance(raw_hashes, dict) else None
        after_sha = info.get("after_sha256") if isinstance(info, dict) else None
        rec_ident = _recorded_created_ident(rel_path, created_inodes, raw_key=raw_key)
        dest = root / rel_path
        read_res = _read_regular_nofollow(dest)
        if read_res is None:
            continue
        if read_res is _UNSTABLE_READ:
            raise _legacy_txn_ownership_unproven_error(
                root, proposal_id, f"unstable_live_page:{rel_path}"
            )
        if read_res is _NON_REGULAR:
            try:
                lst = os.lstat(dest)
            except FileNotFoundError:
                continue
            if rec_ident is not None and (lst.st_dev, lst.st_ino) == rec_ident:
                raise _legacy_txn_ownership_unproven_error(
                    root, proposal_id, f"created_page_still_live:{rel_path}"
                )
            continue
        fst, cur_bytes = read_res
        if rec_ident is not None and (fst.st_dev, fst.st_ino) == rec_ident:
            raise _legacy_txn_ownership_unproven_error(
                root, proposal_id, f"created_page_still_live:{rel_path}"
            )
        if audit._is_sha256(after_sha) and hashlib.sha256(cur_bytes).hexdigest() == after_sha:
            raise _legacy_txn_ownership_unproven_error(
                root, proposal_id, f"created_page_matches_after_hash:{rel_path}"
            )


def _verify_legacy_txn_ownership(
    root: Path,
    txn_dir: Path,
    proposal_id: str,
    entry: dict[str, Any],
    norm_modified: list[str],
    norm_created: list[str],
    raw_by_canonical: dict[str, str],
    *,
    status: str,
    conflicting_paths: set[str] | None = None,
) -> None:
    """Prove by bytes that legacy bare ``txn/<id>/`` belongs to ``entry`` before any restore or quarantine."""
    try:
        st = os.lstat(txn_dir)
    except FileNotFoundError:
        if status == "pending":
            raise _legacy_txn_evidence_missing_error(root, proposal_id) from None
        return
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ValidateInputError(
            f"control_tree_unsafe:.octopus-kb/txn/{proposal_id} "
            f"(control_dir_symlink:.octopus-kb/txn/{proposal_id})"
        )

    vault_real = root.resolve()
    dirs, non_dirs = _check_subtree_entries_safe(vault_real, txn_dir)

    raw_hashes = entry.get("file_hashes")
    raw_modified = list(entry.get("modified") or [])
    raw_created = list(entry.get("created") or [])
    if not isinstance(raw_hashes, dict) or not audit.has_valid_file_hashes(
        raw_hashes, raw_modified, raw_created
    ):
        raise _legacy_txn_ownership_unproven_error(root, proposal_id, "missing_file_hashes")

    expected_backups = set(norm_modified)
    expected_staged = set(norm_modified) | set(norm_created)
    txn_parts = (".octopus-kb", "txn", proposal_id)
    seen_backups: set[str] = set()
    seen_staged: set[str] = set()

    for entry_path, _ in non_dirs:
        entry_parts = _relative_lexical_parts(root, entry_path)
        entry_rel = "/".join(entry_parts)
        if entry_parts[:3] != txn_parts or len(entry_parts) < 5 or entry_parts[3] not in ("backup", "new"):
            raise _legacy_txn_ownership_unproven_error(root, proposal_id, f"unverifiable_entry:{entry_rel}")
        try:
            sub_norm = normalize_rel_path("/".join(entry_parts[4:]))
        except ValueError as exc:
            raise _legacy_txn_ownership_unproven_error(
                root, proposal_id, f"unverifiable_entry:{entry_rel}"
            ) from exc
        raw_key = raw_by_canonical.get(sub_norm)
        info = raw_hashes.get(raw_key) if raw_key is not None else None

        if entry_parts[3] == "backup":
            if sub_norm not in expected_backups or not isinstance(info, dict):
                raise _legacy_txn_ownership_unproven_error(
                    root, proposal_id, f"missing_before_hash:{sub_norm}"
                )
            expected_sha = info.get("before_sha256")
            if not audit._is_sha256(expected_sha):
                raise _legacy_txn_ownership_unproven_error(
                    root, proposal_id, f"missing_before_hash:{sub_norm}"
                )
            read_res = _read_regular_nofollow(entry_path)
            if read_res is None or read_res is _NON_REGULAR or read_res is _UNSTABLE_READ:
                raise _legacy_txn_ownership_unproven_error(
                    root, proposal_id, f"unreadable_backup:{sub_norm}"
                )
            if hashlib.sha256(read_res[1]).hexdigest() != expected_sha:
                raise _legacy_txn_ownership_unproven_error(
                    root, proposal_id, f"backup_hash_mismatch:{sub_norm}"
                )
            seen_backups.add(sub_norm)
        else:
            if sub_norm not in expected_staged or not isinstance(info, dict):
                raise _legacy_txn_ownership_unproven_error(
                    root, proposal_id, f"missing_after_hash:{sub_norm}"
                )
            expected_sha = info.get("after_sha256")
            if not audit._is_sha256(expected_sha):
                raise _legacy_txn_ownership_unproven_error(
                    root, proposal_id, f"missing_after_hash:{sub_norm}"
                )
            read_res = _read_regular_nofollow(entry_path)
            if read_res is None or read_res is _NON_REGULAR or read_res is _UNSTABLE_READ:
                raise _legacy_txn_ownership_unproven_error(
                    root, proposal_id, f"unreadable_staged:{sub_norm}"
                )
            if hashlib.sha256(read_res[1]).hexdigest() != expected_sha:
                raise _legacy_txn_ownership_unproven_error(
                    root, proposal_id, f"staged_hash_mismatch:{sub_norm}"
                )
            seen_staged.add(sub_norm)

    allowed_backup_dirs = _dir_ancestors(expected_backups)
    allowed_new_dirs = _dir_ancestors(expected_staged)
    for dir_path in dirs:
        dir_parts = _relative_lexical_parts(root, dir_path)
        dir_rel = "/".join(dir_parts)
        if dir_parts[:3] != txn_parts or len(dir_parts) < 4 or dir_parts[3] not in ("backup", "new"):
            raise _legacy_txn_ownership_unproven_error(root, proposal_id, f"unverifiable_dir:{dir_rel}")
        if len(dir_parts) > 4:
            try:
                sub_dir = normalize_rel_path("/".join(dir_parts[4:]))
            except ValueError as exc:
                raise _legacy_txn_ownership_unproven_error(
                    root, proposal_id, f"unverifiable_dir:{dir_rel}"
                ) from exc
            allowed_dirs = allowed_backup_dirs if dir_parts[3] == "backup" else allowed_new_dirs
            if sub_dir not in allowed_dirs:
                raise _legacy_txn_ownership_unproven_error(root, proposal_id, f"unverifiable_dir:{dir_rel}")

    if status == "rolled_back_with_conflicts":
        norm_conflicts_cf = {normalize_rel_path(c).casefold() for c in (conflicting_paths or ())}
        required_backups = {m for m in expected_backups if m.casefold() in norm_conflicts_cf}
        for rel_path in sorted(required_backups):
            if rel_path not in seen_backups:
                raise _legacy_txn_ownership_unproven_error(
                    root, proposal_id, f"missing_backup:{rel_path}"
                )
        if not seen_backups and not seen_staged:
            raise _legacy_txn_ownership_unproven_error(root, proposal_id, "missing_txn_evidence")
    else:
        for rel_path in sorted(expected_backups):
            if rel_path not in seen_backups:
                raise _legacy_txn_ownership_unproven_error(
                    root, proposal_id, f"missing_backup:{rel_path}"
                )
        for rel_path in sorted(expected_staged):
            if rel_path not in seen_staged:
                raise _legacy_txn_ownership_unproven_error(
                    root, proposal_id, f"missing_staged:{rel_path}"
                )
        if not seen_backups and not seen_staged:
            raise _legacy_txn_ownership_unproven_error(root, proposal_id, "missing_txn_evidence")


def require_no_open_transaction(root: Path) -> None:
    """Refuse mutating operations if ANY proposal in ``root`` has an open transaction."""
    try:
        open_txn = audit.find_open_transaction(root)
    except (ValidateInputError, ValidateRuntimeError):
        raise
    except OSError as exc:
        raise ValidateRuntimeError(str(exc)) from exc
    if open_txn is not None:
        oid = open_txn["proposal_id"]
        if open_txn.get("status") == "orphan":
            raise _orphan_txn_error(root, oid)
        if open_txn.get("status") == "legacy_txn_ambiguous":
            raise _legacy_txn_ambiguous_error(root, oid)
        raise ValidateInputError(
            f"vault_has_open_transaction:{oid} "
            f"(status={open_txn['status']}; run {audit.format_recover_cmd(root, oid)} first)"
        )


def _read_fd_all(fd: int) -> bytes:
    chunks: list[bytes] = []
    while True:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


_NON_REGULAR = object()
_UNSTABLE_READ = object()


def _read_regular_nofollow(path: Path) -> tuple[os.stat_result, bytes] | None | object:
    """Open ``path`` with ``O_NOFOLLOW``, verify regular file and R4 stability, return ``(fstat, bytes)``.

    Returns ``None`` ONLY on ``FileNotFoundError``, ``_NON_REGULAR`` on symlink (``ELOOP``)
    or non-regular file, and ``_UNSTABLE_READ`` if the R4 stat stamp changed across the read.
    Any other ``OSError`` propagates.
    """
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return _NON_REGULAR
        raise
    try:
        fst_before = os.fstat(fd)
        if not stat.S_ISREG(fst_before.st_mode):
            return _NON_REGULAR
        stamp_before = stat_stamp(fst_before)
        data = _read_fd_all(fd)
        fst_after = os.fstat(fd)
        if stat_stamp(fst_after) != stamp_before:
            return _UNSTABLE_READ
    finally:
        os.close(fd)
    try:
        lst_after = os.lstat(path)
    except FileNotFoundError:
        return _UNSTABLE_READ
    if (
        stat.S_ISLNK(lst_after.st_mode)
        or not stat.S_ISREG(lst_after.st_mode)
        or stat_stamp(lst_after) != stamp_before
    ):
        return _UNSTABLE_READ
    return fst_before, data


def _create_short_temp_file(
    directory: Path,
    prefix: str,
    *,
    create_mode: int = 0o600,
) -> tuple[int, Path]:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    for _ in range(128):
        candidate = directory / f"{prefix}{secrets.token_hex(4)}.tmp"
        try:
            fd = os.open(candidate, flags, create_mode)
        except FileExistsError:
            continue
        return fd, candidate
    raise OSError(errno.EEXIST, f"could not allocate temporary file in {directory}")


def guarded_replace(
    path: Path,
    expected: str | None | object,
    data: bytes,
    *,
    temp_prefix: str | None = None,
    create_mode: int | None = None,
    exact_mode: bool = False,
    on_created: Callable[[tuple[int, int] | None], None] | None = None,
    on_published: Callable[[tuple[int, int]], None] | None = None,
    expected_ident: tuple[int, int] | None = None,
    expected_mode: int | None = None,
) -> MutationOutcome:
    """Atomically write ``data`` to ``path`` iff ``path`` still matches ``expected``.

    Rule (b): write and fsync temp file first, then run the final comparison immediately
    before ``os.replace`` / ``os.link``, then fsync ``path.parent``.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    open_mode = 0o600 if create_mode is None else create_mode
    if temp_prefix is not None or create_mode is not None:
        fd, tmp_path = _create_short_temp_file(
            path.parent, temp_prefix or ".okb-", create_mode=open_mode
        )
    else:
        stem_prefix = f".{path.stem}."
        if len(stem_prefix.encode("utf-8")) > 200:
            fd, tmp_path = _create_short_temp_file(path.parent, ".okb-", create_mode=open_mode)
        else:
            fd, tmp_name = tempfile.mkstemp(prefix=stem_prefix, suffix=".tmp", dir=path.parent)
            tmp_path = Path(tmp_name)
    keep_tmp = False
    try:
        with os.fdopen(fd, "wb") as handle:
            if exact_mode and create_mode is not None:
                target_mode = create_mode & 0o777
                pre_stat = os.fstat(handle.fileno())
                if (stat.S_IMODE(pre_stat.st_mode) & 0o777) != target_mode:
                    os.fchmod(handle.fileno(), target_mode)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            tmp_stat = os.fstat(handle.fileno())

        if expected is None or expected == "absent":
            if _destination_exists(path):
                return MutationOutcome(ok=False, reason="target_already_exists")
            try:
                os.link(tmp_path, path)
                dev_ino = (tmp_stat.st_dev, tmp_stat.st_ino)
            except FileExistsError:
                return MutationOutcome(ok=False, reason="target_already_exists")
            except OSError as exc:
                if exc.errno not in _HARDLINK_FALLBACK_ERRNOS:
                    raise
                try:
                    dev_ino = _exclusive_create_bytes(
                        path,
                        data,
                        create_mode=create_mode,
                        exact_mode=exact_mode,
                        on_created=on_created,
                    )
                except FileExistsError:
                    return MutationOutcome(ok=False, reason="target_already_exists")
            else:
                if on_created is not None:
                    on_created(dev_ino)
            if on_published is not None:
                on_published(dev_ino)
            fsync_dir(path.parent)
            return MutationOutcome(ok=True, dev_ino=dev_ino)

        if expected is not _LEGACY_UNCHECKED:
            if not isinstance(expected, str):
                return MutationOutcome(ok=False, reason="changed_since_txn")
            read_res = _read_regular_nofollow(path)
            if read_res is _UNSTABLE_READ:
                return MutationOutcome(ok=False, reason="unstable_read")
            if read_res is None or read_res is _NON_REGULAR:
                return MutationOutcome(ok=False, reason="changed_since_txn")
            fst, actual_bytes = read_res
            actual_sha = hashlib.sha256(actual_bytes).hexdigest()
            if actual_sha != expected:
                return MutationOutcome(ok=False, reason="changed_since_txn", actual_sha=actual_sha)
            if expected_ident is not None and (fst.st_dev, fst.st_ino) != expected_ident:
                return MutationOutcome(ok=False, reason="identity_mismatch")
            if expected_mode is not None and (stat.S_IMODE(fst.st_mode) & 0o777) != (
                expected_mode & 0o777
            ):
                return MutationOutcome(ok=False, reason="mode_mismatch")
            try:
                cur_st = os.lstat(path)
            except FileNotFoundError:
                return MutationOutcome(ok=False, reason="changed_since_txn")
            if (
                stat.S_ISLNK(cur_st.st_mode)
                or not stat.S_ISREG(cur_st.st_mode)
                or stat_stamp(cur_st) != stat_stamp(fst)
            ):
                return MutationOutcome(ok=False, reason="unstable_read")
            if expected_mode is not None and (stat.S_IMODE(cur_st.st_mode) & 0o777) != (
                expected_mode & 0o777
            ):
                return MutationOutcome(ok=False, reason="mode_mismatch")

        os.replace(tmp_path, path)
        keep_tmp = True
        dev_ino = (tmp_stat.st_dev, tmp_stat.st_ino)
        if on_published is not None:
            on_published(dev_ino)
        fsync_dir(path.parent)
        return MutationOutcome(ok=True, dev_ino=dev_ino)
    finally:
        if not keep_tmp:
            tmp_path.unlink(missing_ok=True)


def guarded_unlink(
    path: Path,
    expected_ident: tuple[int, int],
    *,
    expected_sha: str | None = None,
    absent_guard: Path | None = None,
) -> MutationOutcome:
    """Unlink ``path`` iff its identity matches ``expected_ident`` (and optional content hash).

    Follows Rule (b) strictly: any content hash verification runs BEFORE the optional
    ``absent_guard`` lstat check and the final ``os.lstat`` identity check, which is
    immediately followed by ``os.unlink``. Opens with ``O_NONBLOCK`` where available so
    a swapped named pipe fails cleanly via ``fstat`` instead of blocking.
    """
    stamp_before: tuple[int, int, int, int, int] | None = None
    if expected_sha is not None:
        flags = os.O_RDONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        if hasattr(os, "O_NONBLOCK"):
            flags |= os.O_NONBLOCK
        try:
            rfd = os.open(path, flags)
        except FileNotFoundError:
            return MutationOutcome(ok=True, skipped=True)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENXIO, errno.EOPNOTSUPP):
                return MutationOutcome(ok=False, reason="identity_mismatch")
            raise
        try:
            fst_before = os.fstat(rfd)
            if not stat.S_ISREG(fst_before.st_mode) or (fst_before.st_dev, fst_before.st_ino) != expected_ident:
                return MutationOutcome(ok=False, reason="identity_mismatch")
            stamp_before = stat_stamp(fst_before)
            raw = _read_fd_all(rfd)
            if stat_stamp(os.fstat(rfd)) != stamp_before:
                return MutationOutcome(ok=False, reason="unstable_read")
        finally:
            os.close(rfd)
        if hashlib.sha256(raw).hexdigest() != expected_sha:
            return MutationOutcome(ok=False, reason="changed_since_txn")

    # Confirm the absent guard is still absent immediately before the final identity check.
    if absent_guard is not None:
        try:
            os.lstat(absent_guard)
        except FileNotFoundError:
            pass
        except OSError:
            return MutationOutcome(ok=False, reason="guard_present")
        else:
            return MutationOutcome(ok=False, reason="guard_present")

    # Final comparison immediately before os.unlink (Rule b + R4).
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return MutationOutcome(ok=True, skipped=True)
    if (
        stat.S_ISLNK(st.st_mode)
        or not stat.S_ISREG(st.st_mode)
        or st.st_nlink > 1
        or (st.st_dev, st.st_ino) != expected_ident
    ):
        return MutationOutcome(ok=False, reason="identity_mismatch")
    if stamp_before is not None and stat_stamp(st) != stamp_before:
        return MutationOutcome(ok=False, reason="unstable_read")

    os.unlink(path)
    fsync_dir(path.parent)
    return MutationOutcome(ok=True)


_THREAD_LOCKS = threading.local()


def _held_vault_locks() -> set[tuple[int, int]]:
    held = getattr(_THREAD_LOCKS, "held", None)
    if held is None:
        held = set()
        _THREAD_LOCKS.held = held
    return held


@contextmanager
def _vault_lock(
    root: Path,
    lock_name: str,
    *,
    check_tree: bool = True,
) -> Iterator[None]:
    """Acquire an exclusive per-vault flock under ``.octopus-kb/locks/<lock_name>``."""
    vault_root = Path(root).resolve()
    try:
        lock_dir = require_control_dir(vault_root, "locks", create=True, sync_parent=True)
    except ValidateInputError:
        raise
    except OSError as exc:
        raise ValidateRuntimeError(str(exc)) from exc

    rel_lock = f".octopus-kb/locks/{lock_name}"
    lock_path = lock_dir / lock_name
    try:
        st = os.lstat(lock_path)
    except FileNotFoundError:
        st = None
    if st is not None:
        if stat.S_ISLNK(st.st_mode):
            raise ValidateInputError(
                f"control_tree_unsafe:{rel_lock} (control_dir_symlink:{rel_lock})"
            )
        if not stat.S_ISREG(st.st_mode):
            raise ValidateInputError(f"control_tree_unsafe:{rel_lock}")
        if st.st_nlink > 1:
            raise ValidateInputError(f"control_tree_unsafe:{rel_lock}:hardlink")
    flags = os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(lock_path, flags, 0o666)
    except OSError as exc:
        raise ValidateInputError(
            f"control_tree_unsafe:{rel_lock} (control_dir_symlink:{rel_lock})"
        ) from exc
    if st is None:
        try:
            fsync_dir(lock_dir)
        except OSError as exc:
            os.close(fd)
            raise ValidateRuntimeError(str(exc)) from exc
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise ValidateInputError(f"control_tree_unsafe:{rel_lock}")
        if fst.st_nlink > 1:
            raise ValidateInputError(f"control_tree_unsafe:{rel_lock}:hardlink")
        lock_key = (fst.st_dev, fst.st_ino)
        held = _held_vault_locks()
        if lock_key in held:
            raise ValidateRuntimeError("vault_lock_already_held")
        fcntl.flock(fd, fcntl.LOCK_EX)
        held.add(lock_key)
        try:
            if check_tree:
                try:
                    check_control_tree(vault_root)
                except ValidateInputError:
                    raise
                except OSError as exc:
                    raise ValidateRuntimeError(str(exc)) from exc
            yield
        finally:
            held.discard(lock_key)
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextmanager
def _vault_apply_lock(root: Path) -> Iterator[None]:
    """Acquire an exclusive per-vault apply flock. Must be called ONLY in public entry points.

    Pre-lock validation guards ONLY ``.octopus-kb/locks/apply.lock`` so cooperating
    cleanups in sibling namespaces never fail pre-lock; full ``check_control_tree``
    runs immediately after acquiring ``flock``.
    """
    with _vault_lock(root, "apply.lock", check_tree=True):
        yield


@contextmanager
def _vault_ingest_lock(root: Path) -> Iterator[None]:
    """Acquire an exclusive per-vault ingest flock under ``.octopus-kb/locks/ingest.lock``."""
    with _vault_lock(root, "ingest.lock", check_tree=False):
        yield


def _walk_tree_scandir(root_dir: Path) -> tuple[list[Path], list[tuple[Path, os.stat_result]]]:
    """Recursively enumerate ``root_dir`` using ``os.scandir`` with all ``OSError``s propagated."""
    dirs: list[Path] = []
    non_dirs: list[tuple[Path, os.stat_result]] = []
    stack = [root_dir]
    while stack:
        current = stack.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                entry_path = Path(entry.path)
                est = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(est.st_mode):
                    dirs.append(entry_path)
                    stack.append(entry_path)
                else:
                    non_dirs.append((entry_path, est))
    return dirs, non_dirs


def _relative_lexical_parts(root: Path, target: Path) -> tuple[str, ...]:
    raw_root = Path(root)
    real_root = raw_root.resolve()
    raw_target = Path(target)
    if ".." in raw_target.parts or any("\x00" in p for p in raw_target.parts):
        raise ValidateInputError(f"invalid_ledger_path: {target}")
    for base in (real_root, raw_root):
        try:
            parts = tuple(p for p in raw_target.relative_to(base).parts if p not in ("", "."))
            if parts:
                return parts
        except ValueError:
            continue
    raise ValidateInputError(f"invalid_ledger_path: {target}")


def _normalize_ledger_paths(
    modified: list[Any] | None,
    created: list[Any] | None,
    conflicting_paths: set[str] | None = None,
) -> tuple[list[str], list[str], dict[str, str], frozenset[str]]:
    """Normalise ledger and conflict paths once; refuse any canonical or case-folded alias."""
    norm_modified: list[str] = []
    norm_created: list[str] = []
    raw_by_canonical: dict[str, str] = {}
    seen_cf: dict[str, str] = {}

    def _add(raw: Any, dest: list[str]) -> None:
        if not isinstance(raw, str):
            raise ValidateInputError(f"invalid_ledger_path: {raw!r}")
        try:
            norm = normalize_rel_path(raw)
        except ValueError as exc:
            raise ValidateInputError(f"invalid_ledger_path: {raw}") from exc
        cf = norm.casefold()
        if cf in seen_cf:
            raise ValidateInputError(f"ledger_alias:{norm}")
        seen_cf[cf] = raw
        raw_by_canonical[norm] = raw
        dest.append(norm)

    for raw in modified or []:
        _add(raw, norm_modified)
    for raw in created or []:
        _add(raw, norm_created)

    protected_cf: set[str] = set()
    for raw in conflicting_paths or ():
        if not isinstance(raw, str):
            raise ValidateInputError(f"invalid_ledger_path: {raw!r}")
        try:
            cnorm = normalize_rel_path(raw)
        except ValueError as exc:
            raise ValidateInputError(f"invalid_ledger_path: {raw}") from exc
        protected_cf.add(cnorm.casefold())
    return norm_modified, norm_created, raw_by_canonical, frozenset(protected_cf)


def _check_subtree_entries_safe(
    vault_real: Path, root_dir: Path
) -> tuple[list[Path], list[tuple[Path, os.stat_result]]]:
    """Enumerate ``root_dir`` via ``os.scandir`` (errors propagate) and reject links/non-regulars."""
    dirs, non_dirs = _walk_tree_scandir(root_dir)
    for entry_path, est in non_dirs:
        entry_rel = _rel(entry_path, vault_real)
        if stat.S_ISLNK(est.st_mode):
            raise ValidateInputError(
                f"control_tree_unsafe:{entry_rel} (control_dir_symlink:{entry_rel})"
            )
        if not stat.S_ISREG(est.st_mode):
            raise ValidateInputError(f"control_tree_unsafe:{entry_rel}")
        if est.st_nlink > 1:
            raise ValidateInputError(f"control_tree_unsafe:{entry_rel}:hardlink")
    return dirs, non_dirs


def _dir_ancestors(paths: set[str] | list[str]) -> set[str]:
    return {"/".join(PurePosixPath(p).parts[:d]) for p in paths for d in range(1, len(PurePosixPath(p).parts))}


def _validate_subtree_membership(
    root: Path,
    txn_parts: tuple[str, ...],
    dirs: list[Path],
    non_dirs: list[tuple[Path, os.stat_result]],
    norm_modified: list[str],
    norm_created: list[str],
    protected_cf: frozenset[str],
) -> None:
    """Verify every regular file in a txn subtree is ledger-authorised and every dir is an ancestor."""
    allowed_backup_files = {m for m in norm_modified if m.casefold() not in protected_cf}
    allowed_new_files = set(norm_modified) | set(norm_created)
    allowed_backup_dirs = _dir_ancestors(allowed_backup_files)
    allowed_new_dirs = _dir_ancestors(allowed_new_files)
    for entry_path, _ in non_dirs:
        entry_parts = _relative_lexical_parts(root, entry_path)
        entry_rel = "/".join(entry_parts)
        if entry_parts[:3] != txn_parts or len(entry_parts) < 5 or entry_parts[3] not in ("backup", "new"):
            raise ValidateInputError(f"unlisted_txn_entry:{entry_rel}")
        try:
            sub_norm = normalize_rel_path("/".join(entry_parts[4:]))
        except ValueError as exc:
            raise ValidateInputError(f"unlisted_txn_entry:{entry_rel}") from exc
        if entry_parts[3] == "backup":
            if sub_norm.casefold() in protected_cf:
                raise ValidateInputError(f"invalid_ledger_path: {sub_norm}")
            if sub_norm not in allowed_backup_files:
                raise ValidateInputError(f"unlisted_txn_entry:{entry_rel}")
        elif sub_norm not in allowed_new_files:
            raise ValidateInputError(f"unlisted_txn_entry:{entry_rel}")
    for dir_path in dirs:
        dir_parts = _relative_lexical_parts(root, dir_path)
        dir_rel = "/".join(dir_parts)
        if dir_parts[:3] != txn_parts or len(dir_parts) < 4 or dir_parts[3] not in ("backup", "new"):
            raise ValidateInputError(f"unlisted_txn_entry:{dir_rel}")
        if len(dir_parts) > 4:
            try:
                sub_dir = normalize_rel_path("/".join(dir_parts[4:]))
            except ValueError as exc:
                raise ValidateInputError(f"unlisted_txn_entry:{dir_rel}") from exc
            allowed_dirs = allowed_backup_dirs if dir_parts[3] == "backup" else allowed_new_dirs
            if sub_dir not in allowed_dirs:
                raise ValidateInputError(f"unlisted_txn_entry:{dir_rel}")


def assert_deletable(
    root: Path,
    path: Path,
    txn_dir: Path,
    *,
    ledger_modified: list[str] | None = None,
    ledger_created: list[str] | None = None,
    conflicting_paths: set[str] | None = None,
    is_legacy_dir: bool = False,
) -> bool:
    """Validate containment, component lstat (no symlinks/hardlinks), and ledger membership."""
    vault_real = Path(root).resolve()
    txn_parts = _relative_lexical_parts(root, txn_dir)
    expected_kind = "staging" if is_legacy_dir else "txn"
    if len(txn_parts) != 3 or txn_parts[0] != ".octopus-kb" or txn_parts[1] != expected_kind:
        raise ValidateInputError(f"invalid_staging_path: {txn_dir}")
    if not audit.is_valid_txn_folder_name(txn_parts[2], allow_attempt=not is_legacy_dir):
        raise ValidateInputError(f"invalid_staging_path: {txn_dir}")

    norm_modified, norm_created, _, protected_cf = _normalize_ledger_paths(
        ledger_modified, ledger_created, conflicting_paths
    )

    rel_parts = _relative_lexical_parts(root, path)
    if rel_parts[:3] == txn_parts:
        if len(rel_parts) == 3:
            if is_legacy_dir:
                raise ValidateInputError("invalid_staging_path: refusing to delete legacy staging root")
        elif rel_parts[3] not in ("backup", "new"):
            raise ValidateInputError(f"invalid_ledger_path: {'/'.join(rel_parts)}")
        elif len(rel_parts) > 4:
            if rel_parts[3] != "backup" or ledger_modified is None:
                raise ValidateInputError(f"invalid_ledger_path: {'/'.join(rel_parts)}")
            sub_rel = "/".join(rel_parts[4:])
            try:
                sub_norm = normalize_rel_path(sub_rel)
            except ValueError as exc:
                raise ValidateInputError(f"invalid_ledger_path: {sub_rel}") from exc
            allowed_parents = _dir_ancestors(norm_modified)
            if sub_norm in norm_modified:
                if (sub_norm.casefold() in protected_cf) or (
                    _path_write_boundary_error(vault_real, sub_norm) is not None
                ):
                    raise ValidateInputError(f"invalid_ledger_path: {sub_norm}")
            elif sub_norm not in allowed_parents:
                raise ValidateInputError(f"invalid_ledger_path: {sub_norm}")
    elif rel_parts[0] == "wiki":
        rel_str = "/".join(rel_parts)
        try:
            rel_norm = normalize_rel_path(rel_str)
        except ValueError as exc:
            raise ValidateInputError(f"invalid_ledger_path: {rel_str}") from exc
        if (
            ledger_created is None
            or rel_norm not in norm_created
            or _path_write_boundary_error(vault_real, rel_norm) is not None
        ):
            raise ValidateInputError(f"invalid_ledger_path: {rel_norm}")
    else:
        raise ValidateInputError(f"invalid_ledger_path: {'/'.join(rel_parts)}")

    cur = vault_real
    seen: list[str] = []
    leaf_st: os.stat_result | None = None
    for idx, part in enumerate(rel_parts):
        cur = cur / part
        seen.append(part)
        rel_str = "/".join(seen)
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            return False
        if stat.S_ISLNK(st.st_mode):
            raise ValidateInputError(f"control_tree_unsafe:{rel_str} (control_dir_symlink:{rel_str})")
        if idx < len(rel_parts) - 1:
            if not stat.S_ISDIR(st.st_mode):
                raise ValidateInputError(f"control_tree_unsafe:{rel_str}")
        else:
            leaf_st = st

    assert leaf_st is not None
    resolved_leaf = cur.resolve(strict=True)
    if not resolved_leaf.is_relative_to(vault_real) or resolved_leaf == vault_real:
        raise ValidateInputError(f"invalid_ledger_path: {'/'.join(rel_parts)}")

    leaf_rel = "/".join(rel_parts)
    if stat.S_ISREG(leaf_st.st_mode):
        if leaf_st.st_nlink > 1:
            raise ValidateInputError(f"control_tree_unsafe:{leaf_rel}:hardlink")
        return True
    if stat.S_ISDIR(leaf_st.st_mode):
        dirs, non_dirs = _check_subtree_entries_safe(vault_real, cur)
        _validate_subtree_membership(
            root, txn_parts, dirs, non_dirs, norm_modified, norm_created, protected_cf
        )
        return True
    raise ValidateInputError(f"control_tree_unsafe:{leaf_rel}")


def _delete_validated_tree(
    root: Path,
    target: Path,
    txn_dir: Path,
    *,
    ledger_modified: list[str] | None = None,
    ledger_created: list[str] | None = None,
    conflicting_paths: set[str] | None = None,
    is_legacy_dir: bool = False,
) -> None:
    if assert_deletable(
        root, target, txn_dir, ledger_modified=ledger_modified,
        ledger_created=ledger_created, conflicting_paths=conflicting_paths,
        is_legacy_dir=is_legacy_dir,
    ):
        shutil.rmtree(target)


def _delete_txn_storage(
    root: Path,
    txn_dir: Path,
    *,
    is_legacy_dir: bool,
    modified: list[str],
    created: list[str],
    conflicting_paths: set[str] | None = None,
) -> None:
    """Remove all validated storage for a transaction directory and fsync its parent."""
    if is_legacy_dir:
        children = (txn_dir / "backup", txn_dir / "new")
        for child in children:
            assert_deletable(
                root, child, txn_dir, ledger_modified=modified,
                ledger_created=created, conflicting_paths=conflicting_paths, is_legacy_dir=True,
            )
        for child in children:
            _delete_validated_tree(
                root, child, txn_dir, ledger_modified=modified,
                ledger_created=created, conflicting_paths=conflicting_paths, is_legacy_dir=True,
            )
        if txn_dir.is_dir():
            fsync_dir(txn_dir)
    else:
        _delete_validated_tree(
            root, txn_dir, txn_dir, ledger_modified=modified,
            ledger_created=created, conflicting_paths=conflicting_paths, is_legacy_dir=False,
        )
        if txn_dir.parent.is_dir():
            fsync_dir(txn_dir.parent)


def _delete_validated_file(
    root: Path,
    target: Path,
    txn_dir: Path,
    *,
    ledger_modified: list[str],
    conflicting_paths: set[str],
    is_legacy_dir: bool = False,
) -> bool:
    if assert_deletable(
        root,
        target,
        txn_dir,
        ledger_modified=ledger_modified,
        conflicting_paths=conflicting_paths,
        is_legacy_dir=is_legacy_dir,
    ):
        target.unlink()
        return True
    return False


def _write_bytes_fsync(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(path, data)


def _fsync_tree_dirs(root_dir: Path) -> None:
    if not root_dir.is_dir():
        return
    sub_dirs, _ = _walk_tree_scandir(root_dir)
    for directory in sorted([root_dir, *sub_dirs], key=lambda p: len(p.parts), reverse=True):
        fsync_dir(directory)


def _records_have_entry(
    records: list[dict[str, Any]],
    proposal_id: str,
    attempt: object,
    outcome: str,
) -> bool:
    for item in records:
        if item.get("proposal_id") != proposal_id or item.get("outcome") != outcome:
            continue
        if outcome == "applied":
            effective_att = 1 if "attempt" not in item else item["attempt"]
            if effective_att == attempt:
                return True
        elif item.get("attempt") == attempt:
            return True
    return False


def _cleanup_conflicting_txn_dir(
    root: Path,
    txn_dir: Path,
    is_legacy_dir: bool,
    proposal_id: str,
    modified: list[str],
    created: list[str],
    conflicting_paths: set[str],
) -> None:
    """Enumerate and validate the entire txn tree BEFORE deleting staged ``new/`` or non-conflicting backups."""
    norm_modified, norm_created, _, protected_cf = _normalize_ledger_paths(
        modified, created, conflicting_paths
    )
    new_root = txn_dir / "new"
    backup_root = txn_dir / "backup"

    # Pre-enumeration: validate all direct children, new/, and backup/ BEFORE any deletion.
    if not is_legacy_dir:
        with os.scandir(txn_dir) as entries:
            for entry in entries:
                entry_rel = _rel(Path(entry.path), root.resolve())
                est = entry.stat(follow_symlinks=False)
                if stat.S_ISLNK(est.st_mode):
                    raise ValidateInputError(
                        f"control_tree_unsafe:{entry_rel} (control_dir_symlink:{entry_rel})"
                    )
                if not stat.S_ISDIR(est.st_mode) or entry.name not in ("backup", "new"):
                    raise ValidateInputError(f"unlisted_txn_entry:{entry_rel}")
    if new_root.exists():
        assert_deletable(
            root, new_root, txn_dir, ledger_modified=norm_modified,
            ledger_created=norm_created, is_legacy_dir=is_legacy_dir,
        )
    if backup_root.exists():
        assert_deletable(
            root, backup_root, txn_dir, ledger_modified=norm_modified,
            ledger_created=norm_created, is_legacy_dir=is_legacy_dir,
        )

    _delete_validated_tree(
        root, new_root, txn_dir, ledger_modified=norm_modified,
        ledger_created=norm_created, is_legacy_dir=is_legacy_dir,
    )
    if txn_dir.is_dir():
        fsync_dir(txn_dir)

    if backup_root.is_dir():
        for rel_path in norm_modified:
            if rel_path.casefold() in protected_cf:
                continue
            bfile = backup_root / rel_path
            if _delete_validated_file(
                root, bfile, txn_dir, ledger_modified=norm_modified,
                conflicting_paths=conflicting_paths, is_legacy_dir=is_legacy_dir,
            ):
                if bfile.parent.is_dir():
                    fsync_dir(bfile.parent)

        # Prune empty subdirectories inside backup/ bottom-up via scandir (errors propagate).
        subdirs, _ = _walk_tree_scandir(backup_root)
        for subdir in sorted(subdirs, key=lambda p: len(p.parts), reverse=True):
            try:
                with os.scandir(subdir) as it:
                    if next(it, None) is not None:
                        continue
            except FileNotFoundError:
                continue
            assert_deletable(
                root, subdir, txn_dir, ledger_modified=norm_modified,
                conflicting_paths=conflicting_paths, is_legacy_dir=is_legacy_dir,
            )
            try:
                subdir.rmdir()
            except OSError as exc:
                if exc.errno in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT):
                    continue
                raise
            if subdir.parent.is_dir():
                fsync_dir(subdir.parent)

        _, remaining_files = _walk_tree_scandir(backup_root)
        if not remaining_files:
            _delete_txn_storage(
                root, txn_dir, is_legacy_dir=is_legacy_dir, modified=norm_modified,
                created=norm_created, conflicting_paths=conflicting_paths,
            )
        else:
            fsync_dir(backup_root)
            if txn_dir.is_dir():
                fsync_dir(txn_dir)


def _cleanup_rollback_txn_dir(
    root: Path,
    proposal_id: str,
    *,
    is_legacy_dir: bool,
    modified: list[str],
    created: list[str],
    conflicting_paths: set[str],
    txn_dir: Path | None = None,
) -> None:
    """Clean up staging/txn files after rollback, retaining backups for conflicting paths."""
    if txn_dir is None:
        kind = "staging" if is_legacy_dir else "txn"
        txn_dir = root / ".octopus-kb" / kind / proposal_id
    if conflicting_paths:
        if txn_dir.is_dir():
            _cleanup_conflicting_txn_dir(
                root, txn_dir, is_legacy_dir, proposal_id, modified, created, conflicting_paths
            )
    else:
        _delete_txn_storage(
            root, txn_dir, is_legacy_dir=is_legacy_dir, modified=modified, created=created
        )


def _run_terminal_cleanup(
    root: Path,
    audit_path: Path,
    entry: dict[str, Any],
    proposal_id: str,
) -> bool:
    """Validate terminal audit + paths and execute cleanup; return ``cleanup_pending``."""
    _, attempt_num, _, _ = audit._validate_audit_record(audit_path, entry)
    status = str(entry.get("status"))
    if status not in ("applied", "rolled_back", "rolled_back_with_conflicts"):
        raise ValidateRuntimeError(f"audit_malformed:{audit_path.name}")

    modified = list(entry.get("modified") or [])
    created = list(entry.get("created") or [])
    conflicts = [c for c in (entry.get("conflicts") or []) if isinstance(c, dict)]
    if status == "rolled_back_with_conflicts" and not audit.has_valid_conflicts(
        entry.get("conflicts"), modified, created
    ):
        raise ValidateRuntimeError(f"audit_malformed:{audit_path.name}")

    conflicting_paths = (
        {str(c["path"]) for c in conflicts}
        if status == "rolled_back_with_conflicts"
        else set()
    )
    txn_dir, is_legacy_dir = _resolve_recovery_txn_dir(
        root, proposal_id, entry.get("staging_path"), attempt_num=attempt_num
    )
    norm_modified, norm_created, raw_by_canonical, _ = _validate_recovery_paths(
        root, txn_dir, modified, created, conflicting_paths=conflicting_paths
    )
    is_legacy_bare_txn = not is_legacy_dir and txn_dir.name == proposal_id

    try:
        records = _require_log_consistent(root, proposal_id, entry)
        if is_legacy_bare_txn:
            if status == "rolled_back":
                _verify_legacy_rollback_reflected_on_disk(
                    root,
                    proposal_id,
                    entry,
                    norm_modified,
                    norm_created,
                    raw_by_canonical,
                )
            _verify_legacy_txn_ownership(
                root,
                txn_dir,
                proposal_id,
                entry,
                norm_modified,
                norm_created,
                raw_by_canonical,
                status=status,
                conflicting_paths=conflicting_paths,
            )

        if status == "applied":
            attempt_val = entry.get("attempt")
            has_applied_log = _records_have_entry(records, proposal_id, attempt_num, "applied")
        else:
            attempt_val = None
            has_applied_log = False

        # B7 minimal mitigation: re-fsync key durability barriers before dropping evidence.
        meta_dir = root / ".octopus-kb"
        if meta_dir.is_dir() and not meta_dir.is_symlink():
            fsync_dir(meta_dir)
        fsync_dir(root)
        for ctrl_name in ("rejections", "inbox"):
            ctrl_dir = meta_dir / ctrl_name
            if ctrl_dir.is_dir() and not ctrl_dir.is_symlink():
                fsync_dir(ctrl_dir)

        if status == "applied":
            if not has_applied_log:
                record_apply(
                    root,
                    proposal_id,
                    entry.get("authority") or {"kind": "unledgered"},
                    "applied",
                    attempt=attempt_val if isinstance(attempt_val, int) else None,
                )
            else:
                fsync_regular_file(require_safe_inplace_leaf(root, "apply-log.jsonl"))
            if is_legacy_bare_txn:
                _quarantine_legacy_txn_dir(root, txn_dir, proposal_id)
            else:
                _delete_txn_storage(
                    root, txn_dir, is_legacy_dir=is_legacy_dir, modified=norm_modified, created=norm_created
                )
        elif is_legacy_bare_txn:
            _quarantine_legacy_txn_dir(root, txn_dir, proposal_id)
        else:
            _cleanup_rollback_txn_dir(
                root,
                proposal_id,
                is_legacy_dir=is_legacy_dir,
                modified=norm_modified,
                created=norm_created,
                conflicting_paths=conflicting_paths,
                txn_dir=txn_dir,
            )
        if is_legacy_dir:
            _fsync_legacy_quarantine_parents(root)
        audit.mark_cleanup_done(audit_path)
    except ApplyLogIOError:
        return True
    except (ValidateInputError, ValidateRuntimeError):
        raise
    except OSError:
        return True
    return False


def reconcile_terminal_cleanup(
    root: Path,
    audit_path: Path,
    entry: dict[str, Any],
    proposal_id: str,
) -> ApplyResult:
    """Finish any pending terminal audit sync or post-transition cleanup on recovery."""
    if not entry.get("cleanup_pending"):
        _require_log_consistent(root, proposal_id, entry)
        return audit_status_result(root, audit_path, entry, cleanup_pending=False)

    # First ensure the terminal audit directory itself is durably synced (never lie about terminal state).
    try:
        audit.fsync_dir(audit_path.parent)
    except OSError as exc:
        raise ValidateRuntimeError(str(exc)) from exc

    cleanup_pending = _run_terminal_cleanup(root, audit_path, entry, proposal_id)
    return audit_status_result(root, audit_path, entry, cleanup_pending=cleanup_pending)


def execute_apply_txn(
    root: Path,
    proposal: dict[str, Any],
    proposal_id: str,
    store: ObsidianStore,
    ops: list[CanonicalOp],
    *,
    verdict_final: str | None,
    effective_override: dict[str, list[str]] | None,
    authority: dict[str, Any],
    attempt_num: int,
    introduces_severe_lint: Callable[[Path, dict[str, str]], bool],
    write_decision: Callable[..., Path],
    prepared: PreparedWrite | None = None,
) -> ApplyResult:
    """Execute staged prepare, backup, audit-first commit, and cleanup under the vault lock."""
    owned_txn_dir: Path | None = None
    written_backup: list[str] = []
    written_new: list[str] = []
    pending_published = False
    try:
        txn_name = audit.txn_dir_name(proposal_id, attempt_num)
        txn_root = require_control_dir(root, "txn", create=True, sync_parent=True)
        check_casefold_dir_collision(txn_root, txn_name)
        txn_dir = require_control_dir(root, "txn", txn_name, create=False)
        if txn_dir.exists():
            raise _orphan_txn_error(root, txn_name)

        preflight_prepared = prepared is not None
        if prepared is None:
            try:
                prepared = store.prepare_ops(ops)
            except FrontmatterNotRoundTrippableError:
                write_decision(
                    root,
                    "inbox",
                    proposal,
                    [],
                    status="deferred",
                    reason="frontmatter_not_round_trippable",
                )
                return ApplyResult(
                    status="deferred",
                    verdict="defer",
                    message="frontmatter_not_round_trippable",
                )
        created = [ref.locator for ref in prepared.created]
        modified = [ref.locator for ref in prepared.modified]
        for rel_path in prepared.content_by_path:
            if not is_canonical_rel_path(rel_path):
                raise ValidateInputError(f"noncanonical_path:{rel_path}")
        dir_conflict = find_inconsistent_dir_case(prepared.content_by_path, root)
        if dir_conflict is not None:
            raise ValidateInputError(f"inconsistent_dir_case:{dir_conflict[0]}|{dir_conflict[1]}")

        if not preflight_prepared and introduces_severe_lint(root, prepared.content_by_path):
            write_decision(
                root,
                "rejections",
                proposal,
                [],
                status="rejected_post_lint",
                reason="post-apply lint failed",
            )
            return ApplyResult(status="rejected_post_lint", verdict="reject")

        try:
            os.mkdir(txn_dir)
        except FileExistsError as exc:
            raise _orphan_txn_error(root, txn_name) from exc
        owned_txn_dir = txn_dir
        fsync_dir(txn_root)
        backup_dir = require_control_dir(root, "txn", txn_name, "backup", create=True, sync_parent=True)
        new_dir = require_control_dir(root, "txn", txn_name, "new", create=True, sync_parent=True)

        file_hashes: dict[str, dict[str, str | None]] = {}
        for rel_path, content in prepared.content_by_path.items():
            staged_bytes = content.encode("utf-8")
            after_sha = hashlib.sha256(staged_bytes).hexdigest()
            snap = prepared.snapshots.get(rel_path)
            if snap is not None and snap.exists and snap.raw_bytes is not None:
                before_sha: str | None = snap.before_sha256
                backup_target = backup_dir / rel_path
                _write_bytes_fsync(backup_target, snap.raw_bytes)
                written_backup.append(rel_path)
            else:
                before_sha = None
            file_hashes[rel_path] = {
                "before_sha256": before_sha,
                "after_sha256": after_sha,
            }
            staged_target = new_dir / rel_path
            _write_bytes_fsync(staged_target, staged_bytes)
            written_new.append(rel_path)

        # Durability order (F4 + B7): fsync backup/staged dirs, txn/, .octopus-kb/, vault root, and audit/.
        _fsync_tree_dirs(txn_dir)
        fsync_dir(txn_root)
        fsync_dir(txn_root.parent)
        fsync_dir(root)

        ledger = {
            "created": sorted(created),
            "modified": sorted(modified),
            "staging_path": txn_dir.relative_to(root).as_posix(),
            "file_hashes": file_hashes,
        }
        pending_published = True
        audit_path = audit.write_pending(
            root,
            proposal_id,
            ledger,
            proposal.get("source", {}),
            override=effective_override,
            authority=authority,
            attempt=attempt_num,
        )

        store._expected_before_hashes = {
            rel: info["before_sha256"] for rel, info in file_hashes.items()
        }
        store._on_create_committed = lambda rel, dev, ino: audit.record_created_inode(
            audit_path, rel, dev, ino
        )
        store.apply_ops(ops, prepared=prepared, staged_dir=new_dir)

        target_dirs: set[Path] = set()
        root_resolved = root.resolve()
        for rel_path in prepared.content_by_path:
            parent = (root / rel_path).resolve().parent
            while parent != root_resolved and parent.is_relative_to(root_resolved):
                target_dirs.add(parent)
                parent = parent.parent
        for directory in sorted(target_dirs, key=lambda p: len(p.parts), reverse=True):
            fsync_dir(directory)

        # Terminal transition: failure here (including audit dir fsync EIO) propagates as ValidateRuntimeError.
        audit.mark_applied(audit_path, audit.vault_markdown_sha(root), cleanup_pending=True)
    except Exception as exc:
        if owned_txn_dir is not None and not pending_published:
            _delete_validated_tree(
                root, owned_txn_dir, owned_txn_dir, ledger_modified=written_backup,
                ledger_created=[p for p in written_new if p not in written_backup], is_legacy_dir=False,
            )
        if isinstance(exc, (ValidateInputError, ValidateRuntimeError)):
            raise
        raise ValidateRuntimeError(str(exc)) from exc

    # Post-commit cleanup: transition already succeeded; I/O failure reports applied + cleanup_pending=True.
    cleanup_pending = _run_terminal_cleanup(root, audit_path, _read_audit_entry(audit_path), proposal_id)
    return ApplyResult(
        status="applied",
        verdict=verdict_final,
        audit_path=_rel(audit_path, root),
        cleanup_pending=cleanup_pending,
    )


def _preflight_used_backups(
    root: Path,
    backup: Path,
    modified: list[str],
    file_hashes: dict[str, dict[str, str | None]],
    raw_by_canonical: dict[str, str] | None = None,
) -> tuple[dict[str, bytes] | None, set[str], str | None]:
    """Compute the fixed restore plan once in preflight; propagate all read ``OSError``s."""
    verified_backups: dict[str, bytes] = {}
    preflight_conflicts: set[str] = set()
    for rel_path in modified:
        raw_key = raw_by_canonical.get(rel_path, rel_path) if raw_by_canonical else rel_path
        before_sha = file_hashes[raw_key]["before_sha256"]
        after_sha = file_hashes[raw_key]["after_sha256"]
        dest = root / rel_path
        read_res = _read_regular_nofollow(dest)
        if read_res is None or read_res is _NON_REGULAR or read_res is _UNSTABLE_READ:
            preflight_conflicts.add(rel_path)
            continue
        _, cur_bytes = read_res
        now_sha = hashlib.sha256(cur_bytes).hexdigest()
        if now_sha == before_sha:
            continue
        if now_sha != after_sha:
            preflight_conflicts.add(rel_path)
            continue
        source = backup / rel_path
        backup_res = _read_regular_nofollow(source)
        if backup_res is None or backup_res is _NON_REGULAR or backup_res is _UNSTABLE_READ:
            return None, set(), f"recovery_refused:{rel_path}:backup_missing_or_corrupt"
        _, backup_bytes = backup_res
        if hashlib.sha256(backup_bytes).hexdigest() != before_sha:
            return None, set(), f"recovery_refused:{rel_path}:backup_missing_or_corrupt"
        verified_backups[rel_path] = backup_bytes
    return verified_backups, preflight_conflicts, None


def _preflight_created_paths(
    root: Path,
    created: list[str],
    raw_hashes: dict[str, dict[str, str | None]] | None,
    created_inodes: object,
    raw_by_canonical: dict[str, str],
    *,
    has_hashes: bool,
) -> dict[str, tuple[str, Any]]:
    """Record fixed per-path state (including read + identity check) for every created path before any mutation."""
    plan: dict[str, tuple[str, Any]] = {}
    for rel_path in created:
        dest = root / rel_path
        if has_hashes:
            assert raw_hashes is not None
            raw_key = raw_by_canonical[rel_path]
            expected_sha = raw_hashes[raw_key]["after_sha256"]
            read_res = _read_regular_nofollow(dest)
            if read_res is None:
                plan[rel_path] = ("absent", None)
            elif read_res is _UNSTABLE_READ:
                plan[rel_path] = ("conflict", "unstable_read")
            elif read_res is _NON_REGULAR:
                plan[rel_path] = ("conflict", "changed_since_txn")
            else:
                fst, cur_bytes = read_res
                if fst.st_nlink > 1:
                    plan[rel_path] = ("conflict", "changed_since_txn")
                else:
                    ident = _recorded_created_ident(rel_path, created_inodes, raw_key=raw_key)
                    if ident is None:
                        plan[rel_path] = ("conflict", "missing_create_identity")
                    elif (fst.st_dev, fst.st_ino) != ident:
                        plan[rel_path] = ("conflict", "identity_mismatch")
                    elif hashlib.sha256(cur_bytes).hexdigest() != expected_sha:
                        plan[rel_path] = ("conflict", "changed_since_txn")
                    else:
                        plan[rel_path] = ("unlink", ident)
        else:
            try:
                dest_st = os.lstat(dest)
            except FileNotFoundError:
                plan[rel_path] = ("absent", None)
                continue
            if (
                stat.S_ISLNK(dest_st.st_mode)
                or not stat.S_ISREG(dest_st.st_mode)
                or dest_st.st_nlink > 1
            ):
                plan[rel_path] = ("skip", None)
            else:
                plan[rel_path] = ("unlink", (dest_st.st_dev, dest_st.st_ino))
    return plan


def _check_orphan_or_ambiguous_txn_for_proposal(
    root: Path,
    proposal_id: str,
    attempts_map: dict[int, tuple[Path, dict[str, Any]]],
    *,
    check_numbered_orphans: bool = True,
) -> None:
    """Refuse if ``.octopus-kb/txn/`` has an ambiguous legacy folder (or orphan when requested) for ``proposal_id``."""
    txn_root = require_control_dir(root, "txn", create=False)
    try:
        scanner = os.scandir(txn_root)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise ValidateRuntimeError(str(exc)) from exc
    with scanner as it:
        entries = sorted(it, key=lambda item: item.name)

    want_cf = proposal_id.casefold()
    for entry in entries:
        name = entry.name
        est = entry.stat(follow_symlinks=False)
        if stat.S_ISLNK(est.st_mode):
            raise ValidateInputError(
                f"control_tree_unsafe:.octopus-kb/txn/{name} "
                f"(control_dir_symlink:.octopus-kb/txn/{name})"
            )
        if not stat.S_ISDIR(est.st_mode):
            if audit.is_os_metadata_file(name, est.st_mode):
                continue
            kind, base_id, _ = audit.parse_txn_dir_name(name)
            if kind in ("attempt", "attempt_casefold", "legacy") and base_id.casefold() == want_cf:
                raise audit.unexpected_txn_entry_error(name)
            continue
        kind, base_id, att = audit.parse_txn_dir_name(name)
        if kind in ("attempt", "attempt_casefold") and base_id.casefold() == want_cf:
            if base_id != proposal_id or kind == "attempt_casefold":
                raise ValidateInputError("proposal_id_casefold_collision")
            if check_numbered_orphans:
                assert att is not None
                rec = attempts_map.get(att)
                if rec is None or rec[1].get("staging_path") != f".octopus-kb/txn/{name}":
                    raise _orphan_txn_error(root, name)
        elif kind == "legacy" and base_id.casefold() == want_cf:
            if base_id != proposal_id:
                raise ValidateInputError("proposal_id_casefold_collision")
            decision, _ = audit.resolve_legacy_txn_owner(proposal_id, attempts_map)
            if decision == "orphan":
                raise _orphan_txn_error(root, proposal_id)
            if decision == "ambiguous":
                raise _legacy_txn_ambiguous_error(root, proposal_id)


def recover_locked(
    root: Path,
    proposal_id: str,
    *,
    force_legacy: bool = False,
) -> ApplyResult:
    """Recover a pending proposal transaction per-path under the vault lock."""
    try:
        attempts_map = audit.proposal_audit_attempts(root, proposal_id)
        audit_path = audit.find_entry(root, proposal_id)
    except (ValidateInputError, ValidateRuntimeError):
        raise
    except OSError as exc:
        raise ValidateRuntimeError(str(exc)) from exc
    if audit_path is None:
        _check_orphan_or_ambiguous_txn_for_proposal(
            root, proposal_id, attempts_map, check_numbered_orphans=True
        )
        return ApplyResult(status="nothing_to_recover")
    entry = _read_audit_entry(audit_path)
    status = entry.get("status")
    is_closed_terminal = (
        status in ("applied", "rolled_back", "rolled_back_with_conflicts")
        and not entry.get("cleanup_pending")
    )
    _check_orphan_or_ambiguous_txn_for_proposal(
        root, proposal_id, attempts_map, check_numbered_orphans=is_closed_terminal
    )
    if status in ("applied", "rolled_back", "rolled_back_with_conflicts"):
        return reconcile_terminal_cleanup(root, audit_path, entry, proposal_id)
    if status != "pending":
        return ApplyResult(status="nothing_to_recover", audit_path=_rel(audit_path, root))

    attempt_num = audit.entry_attempt(audit_path)
    txn_dir, is_legacy_dir = _resolve_recovery_txn_dir(
        root, proposal_id, entry.get("staging_path"), attempt_num=attempt_num, attempts_map=attempts_map
    )
    is_legacy_bare_txn = not is_legacy_dir and txn_dir.name == proposal_id
    backup = txn_dir / "backup"

    modified = entry.get("modified", [])
    created = entry.get("created", [])
    if not isinstance(modified, list) or not isinstance(created, list):
        raise ValidateInputError("invalid_ledger_path")
    norm_modified, norm_created, raw_by_canonical, _ = _validate_recovery_paths(
        root, txn_dir, modified, created
    )

    is_legacy_audit = audit.is_legacy_filename(audit_path)
    has_file_hashes_field = "file_hashes" in entry
    raw_hashes = entry.get("file_hashes")
    created_inodes = entry.get("created_inodes")

    verified_backups: dict[str, bytes] = {}
    preflight_conflicts: set[str] = set()
    try:
        _require_log_consistent(root, proposal_id, entry, attempts_map=attempts_map)
        if is_legacy_bare_txn:
            _verify_legacy_txn_ownership(
                root,
                txn_dir,
                proposal_id,
                entry,
                norm_modified,
                norm_created,
                raw_by_canonical,
                status="pending",
            )
        if not has_file_hashes_field:
            if not is_legacy_audit:
                raise ValidateRuntimeError(f"audit_malformed:{audit_path.name}")
            if not force_legacy:
                return ApplyResult(
                    status="recovery_refused",
                    audit_path=_rel(audit_path, root),
                    message=f"recovery_refused:legacy_ledger_requires_force_legacy (see {_RECOVERY_GUIDE})",
                )
            for rel_path in norm_modified:
                source = backup / rel_path
                backup_res = _read_regular_nofollow(source)
                if backup_res is None or backup_res is _NON_REGULAR or backup_res is _UNSTABLE_READ:
                    refusal_msg = _annotate_missing_backup_quarantine(
                        root,
                        backup,
                        proposal_id,
                        f"recovery_refused:{rel_path}:backup_missing_or_corrupt",
                    )
                    return ApplyResult(
                        status="recovery_refused",
                        audit_path=_rel(audit_path, root),
                        message=refusal_msg,
                    )
                verified_backups[rel_path] = backup_res[1]
            has_hashes = False
        else:
            if not audit.has_valid_file_hashes(raw_hashes, modified, created):
                raise ValidateRuntimeError(f"audit_malformed:{audit_path.name}")
            assert isinstance(raw_hashes, dict)
            checked_backups, preflight_conflicts, refusal = _preflight_used_backups(
                root, backup, norm_modified, raw_hashes, raw_by_canonical
            )
            if refusal is not None:
                return ApplyResult(
                    status="recovery_refused",
                    audit_path=_rel(audit_path, root),
                    message=_annotate_missing_backup_quarantine(root, backup, proposal_id, refusal),
                )
            assert checked_backups is not None
            verified_backups = checked_backups
            has_hashes = True

        created_plan = _preflight_created_paths(
            root,
            norm_created,
            raw_hashes if has_hashes and isinstance(raw_hashes, dict) else None,
            created_inodes,
            raw_by_canonical,
            has_hashes=has_hashes,
        )
    except (ValidateInputError, ValidateRuntimeError):
        raise
    except OSError as exc:
        raise ValidateRuntimeError(str(exc)) from exc

    dirs_to_sync: set[Path] = set()
    root_resolved = root.resolve()

    def _collect_ledger_dirs(path: Path) -> None:
        parent = path.resolve().parent
        while parent != root_resolved and parent.is_relative_to(root_resolved):
            if parent.is_dir() and not parent.is_symlink():
                dirs_to_sync.add(parent)
            parent = parent.parent

    conflicts: list[dict[str, str]] = []
    conflicting_paths: set[str] = set()

    try:
        for rel_path in norm_modified:
            destination = root / rel_path
            _collect_ledger_dirs(destination)
            if has_hashes:
                assert isinstance(raw_hashes, dict)
                raw_key = raw_by_canonical[rel_path]
                before_sha = raw_hashes[raw_key]["before_sha256"]
                after_sha = raw_hashes[raw_key]["after_sha256"]
                if rel_path in preflight_conflicts:
                    conflicts.append({"path": rel_path, "reason": "changed_since_txn"})
                    conflicting_paths.add(rel_path)
                    continue
                if rel_path not in verified_backups:
                    # Was already at before_sha during preflight; never add to restore plan after preflight.
                    read_res = _read_regular_nofollow(destination)
                    if read_res is None or read_res is _NON_REGULAR or read_res is _UNSTABLE_READ:
                        conflicts.append({"path": rel_path, "reason": "changed_since_txn"})
                        conflicting_paths.add(rel_path)
                    elif hashlib.sha256(read_res[1]).hexdigest() != before_sha:
                        conflicts.append({"path": rel_path, "reason": "changed_since_txn"})
                        conflicting_paths.add(rel_path)
                    continue
                outcome = guarded_replace(destination, after_sha, verified_backups[rel_path])
                if not outcome.ok:
                    if outcome.actual_sha == before_sha:
                        continue
                    conflicts.append({"path": rel_path, "reason": outcome.reason or "changed_since_txn"})
                    conflicting_paths.add(rel_path)
                    continue
            else:
                guarded_replace(destination, _LEGACY_UNCHECKED, verified_backups[rel_path])
            _collect_ledger_dirs(destination)

        for rel_path in norm_created:
            destination = root / rel_path
            _collect_ledger_dirs(destination)
            state, detail = created_plan[rel_path]
            if state == "conflict":
                conflicts.append({"path": rel_path, "reason": str(detail)})
                conflicting_paths.add(rel_path)
                continue
            if state == "absent":
                try:
                    os.lstat(destination)
                except FileNotFoundError:
                    continue
                if has_hashes:
                    conflicts.append({"path": rel_path, "reason": "changed_since_txn"})
                    conflicting_paths.add(rel_path)
                continue
            if state == "skip":
                continue
            assert state == "unlink" and isinstance(detail, tuple)
            if has_hashes:
                assert isinstance(raw_hashes, dict)
                raw_key = raw_by_canonical[rel_path]
                if assert_deletable(
                    root, destination, txn_dir, ledger_created=norm_created, is_legacy_dir=is_legacy_dir
                ):
                    outcome = guarded_unlink(
                        destination,
                        detail,
                        expected_sha=raw_hashes[raw_key]["after_sha256"],
                    )
                    if not outcome.ok:
                        conflicts.append({"path": rel_path, "reason": outcome.reason or "changed_since_txn"})
                        conflicting_paths.add(rel_path)
            elif assert_deletable(
                root, destination, txn_dir, ledger_created=norm_created, is_legacy_dir=is_legacy_dir
            ):
                guarded_unlink(destination, detail)

        # Durability (M4): fsync EVERY ledger path's parent directory on every run, even skipped paths.
        for directory in sorted(dirs_to_sync, key=lambda p: len(p.parts), reverse=True):
            fsync_dir(directory)

        # Terminal audit transition: failure here propagates as ValidateRuntimeError (never report terminal).
        if conflicts:
            audit.mark_rolled_back_with_conflicts(audit_path, conflicts, cleanup_pending=True)
        else:
            audit.mark_rolled_back(audit_path, cleanup_pending=True)
    except (ValidateInputError, ValidateRuntimeError):
        raise
    except Exception as exc:
        raise ValidateRuntimeError(str(exc)) from exc

    # Post-rollback cleanup: transition already succeeded; I/O failure reports cleanup_pending=True.
    final_status = "rolled_back_with_conflicts" if conflicts else "rolled_back"
    cleanup_pending = _run_terminal_cleanup(root, audit_path, _read_audit_entry(audit_path), proposal_id)
    return ApplyResult(
        status=final_status,
        audit_path=_rel(audit_path, root),
        conflicts=conflicts,
        cleanup_pending=cleanup_pending,
    )


def _path_write_boundary_error(vault: Path, target: str) -> str | None:
    if not isinstance(target, str) or not target:
        return f"operation target is invalid: {target!r}"
    try:
        contained_destination(vault, target)
    except VaultRootError as exc:
        return f"operation target rejected ({exc.reason}): {target}"
    return None


def _resolve_recovery_txn_dir(
    root: Path,
    proposal_id: str,
    raw_staging: object,
    *,
    attempt_num: int | None = None,
    attempts_map: dict[int, tuple[Path, dict[str, Any]]] | None = None,
) -> tuple[Path, bool]:
    expected_attempt_txn = (
        f".octopus-kb/txn/{audit.txn_dir_name(proposal_id, attempt_num)}"
        if attempt_num is not None
        else None
    )
    expected_legacy_txn = f".octopus-kb/txn/{proposal_id}"
    expected_legacy_staging = f".octopus-kb/staging/{proposal_id}"
    if raw_staging == expected_legacy_staging:
        is_legacy = True
        kind = "staging"
        folder = proposal_id
    elif expected_attempt_txn is not None and raw_staging == expected_attempt_txn:
        is_legacy = False
        kind = "txn"
        folder = audit.txn_dir_name(proposal_id, attempt_num)
    elif raw_staging == expected_legacy_txn:
        resolved_attempts = (
            attempts_map
            if attempts_map is not None
            else audit.proposal_audit_attempts(root, proposal_id)
        )
        decision, owner_att = audit.resolve_legacy_txn_owner(proposal_id, resolved_attempts)
        if decision != "owned" or (attempt_num is not None and owner_att != attempt_num):
            raise _legacy_txn_ambiguous_error(root, proposal_id)
        is_legacy = False
        kind = "txn"
        folder = proposal_id
    else:
        raise ValidateInputError(f"invalid_staging_path: {raw_staging!r}")

    base = require_control_dir(root, kind, create=False)
    check_casefold_dir_collision(base, folder)
    txn_dir = require_control_dir(root, kind, folder, create=False)
    backup_dir = require_control_dir(root, kind, folder, "backup", create=False)
    new_dir = require_control_dir(root, kind, folder, "new", create=False)
    if is_legacy:
        vault_real = root.resolve()
        if backup_dir.exists():
            _check_subtree_entries_safe(vault_real, backup_dir)
        if new_dir.exists():
            _check_subtree_entries_safe(vault_real, new_dir)

    base_resolved = base.resolve()
    txn_resolved = txn_dir.resolve()
    if not txn_resolved.is_relative_to(base_resolved) or txn_resolved == base_resolved:
        raise ValidateInputError("invalid_staging_path")
    return txn_dir, is_legacy


def _has_symlink_component(base: Path, rel_parts: tuple[str, ...]) -> bool:
    cur = base
    for part in rel_parts:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            return False
        if stat.S_ISLNK(st.st_mode):
            return True
    return False


def _validate_recovery_paths(
    root: Path,
    txn_dir: Path,
    modified: list[Any],
    created: list[Any],
    *,
    conflicting_paths: set[str] | None = None,
) -> tuple[list[str], list[str], dict[str, str], frozenset[str]]:
    norm_modified, norm_created, raw_by_canonical, protected_cf = _normalize_ledger_paths(
        modified, created, conflicting_paths
    )
    root_resolved = root.resolve()
    backup_resolved = (txn_dir / "backup").resolve()
    for rel_path in [*norm_modified, *norm_created]:
        err = _path_write_boundary_error(root, rel_path)
        if err is not None:
            raise ValidateInputError(f"invalid_ledger_path: {rel_path}")
        parts = PurePosixPath(rel_path).parts
        if _has_symlink_component(root, parts):
            raise ValidateInputError(f"invalid_ledger_path: {rel_path}")
        dest_resolved = (root / rel_path).resolve()
        if not dest_resolved.is_relative_to(root_resolved) or dest_resolved == root_resolved:
            raise ValidateInputError(f"invalid_ledger_path: {rel_path}")
        if _has_symlink_component(txn_dir / "backup", parts):
            raise ValidateInputError(f"invalid_ledger_path: {rel_path}")
        backup_target_resolved = (txn_dir / "backup" / rel_path).resolve()
        if (
            not backup_target_resolved.is_relative_to(backup_resolved)
            or backup_target_resolved == backup_resolved
        ):
            raise ValidateInputError(f"invalid_ledger_path: {rel_path}")
    return norm_modified, norm_created, raw_by_canonical, protected_cf


def _recorded_created_ident(
    rel_path: str,
    created_inodes: object,
    *,
    raw_key: str | None = None,
) -> tuple[int, int] | None:
    if not isinstance(created_inodes, dict):
        return None
    info = created_inodes.get(raw_key) if raw_key is not None and raw_key in created_inodes else created_inodes.get(rel_path)
    if not isinstance(info, dict):
        return None
    rec_dev = info.get("st_dev")
    rec_ino = info.get("st_ino")
    if (
        isinstance(rec_dev, bool)
        or not isinstance(rec_dev, int)
        or isinstance(rec_ino, bool)
        or not isinstance(rec_ino, int)
    ):
        return None
    return (rec_dev, rec_ino)


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _read_audit_entry(audit_path: Path) -> dict[str, Any]:
    try:
        data = _read_json(audit_path)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidateRuntimeError(f"audit_unreadable:{audit_path.name}") from exc
    if not isinstance(data, dict):
        raise ValidateRuntimeError(f"audit_unreadable:{audit_path.name}")
    return data


def _rel(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()
