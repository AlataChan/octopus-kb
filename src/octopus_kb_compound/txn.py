"""Transaction locking, staged commit execution, and crash recovery."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterator

from octopus_kb_compound import audit
from octopus_kb_compound.adapters.obsidian.store import (
    FrontmatterNotRoundTrippableError,
    ObsidianStore,
    _HARDLINK_FALLBACK_ERRNOS,
    _destination_exists,
    _exclusive_create_bytes,
)
from octopus_kb_compound.ckr.operations import CanonicalOp
from octopus_kb_compound.lineage import record_apply
from octopus_kb_compound.proposals import ValidateInputError, ValidateRuntimeError
from octopus_kb_compound.resolver import (
    VaultRootError,
    atomic_write_bytes,
    check_casefold_dir_collision,
    check_control_tree,
    contained_destination,
    fsync_dir,
    require_control_dir,
)


_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_LEGACY_UNCHECKED = object()


@dataclass(frozen=True, slots=True)
class MutationOutcome:
    """Result of a guarded page mutation (replace/create or unlink)."""

    ok: bool
    reason: str | None = None
    dev_ino: tuple[int, int] | None = None
    skipped: bool = False
    actual_sha: str | None = None


def _read_fd_all(fd: int) -> bytes:
    chunks: list[bytes] = []
    while True:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def _read_regular_nofollow(path: Path) -> tuple[os.stat_result, bytes] | None:
    """Open ``path`` with ``O_NOFOLLOW``, verify regular file, and return ``(fstat, bytes)``."""
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            return None
        return fst, _read_fd_all(fd)
    finally:
        os.close(fd)


def guarded_replace(
    path: Path,
    expected: str | None | object,
    data: bytes,
) -> MutationOutcome:
    """Atomically write ``data`` to ``path`` iff ``path`` still matches ``expected``.

    Follows Rule (b) strictly:
      1. Write and fsync the temp file in ``path.parent``.
      2. Perform the final comparison against ``expected`` (SHA-256 hex or ``"absent"``).
      3. Immediately invoke ``os.replace`` / ``os.link`` with no other I/O in between.
      4. Fsync ``path.parent``.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.stem}.",
        suffix=".tmp",
        dir=path.parent,
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        tmp_stat = os.lstat(tmp_path)

        if expected is None or expected == "absent":
            if _destination_exists(path):
                tmp_path.unlink(missing_ok=True)
                return MutationOutcome(ok=False, reason="target_already_exists")
            try:
                os.link(tmp_path, path)
                dev_ino = (tmp_stat.st_dev, tmp_stat.st_ino)
            except FileExistsError:
                tmp_path.unlink(missing_ok=True)
                return MutationOutcome(ok=False, reason="target_already_exists")
            except OSError as exc:
                if exc.errno in _HARDLINK_FALLBACK_ERRNOS:
                    tmp_path.unlink(missing_ok=True)
                    try:
                        dev_ino = _exclusive_create_bytes(path, data)
                    except FileExistsError:
                        return MutationOutcome(ok=False, reason="target_already_exists")
                else:
                    raise
            else:
                tmp_path.unlink(missing_ok=True)
            fsync_dir(path.parent)
            return MutationOutcome(ok=True, dev_ino=dev_ino)

        if expected is not _LEGACY_UNCHECKED:
            if not isinstance(expected, str):
                tmp_path.unlink(missing_ok=True)
                return MutationOutcome(ok=False, reason="changed_since_txn")
            read_res = _read_regular_nofollow(path)
            if read_res is None:
                tmp_path.unlink(missing_ok=True)
                return MutationOutcome(ok=False, reason="changed_since_txn")
            fst, actual_bytes = read_res
            actual_sha = hashlib.sha256(actual_bytes).hexdigest()
            if actual_sha != expected:
                tmp_path.unlink(missing_ok=True)
                return MutationOutcome(ok=False, reason="changed_since_txn", actual_sha=actual_sha)
            try:
                cur_st = os.lstat(path)
            except OSError:
                tmp_path.unlink(missing_ok=True)
                return MutationOutcome(ok=False, reason="changed_since_txn")
            if (
                stat.S_ISLNK(cur_st.st_mode)
                or not stat.S_ISREG(cur_st.st_mode)
                or (cur_st.st_dev, cur_st.st_ino) != (fst.st_dev, fst.st_ino)
            ):
                tmp_path.unlink(missing_ok=True)
                return MutationOutcome(ok=False, reason="changed_since_txn")

        os.replace(tmp_path, path)
        fsync_dir(path.parent)
        return MutationOutcome(ok=True, dev_ino=(tmp_stat.st_dev, tmp_stat.st_ino))
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def guarded_unlink(
    path: Path,
    expected_ident: tuple[int, int],
    *,
    expected_sha: str | None = None,
) -> MutationOutcome:
    """Unlink ``path`` iff its identity matches ``expected_ident`` (and optional content hash).

    Follows Rule (b) strictly: any content hash verification runs BEFORE the final
    ``os.lstat`` identity check, which is immediately followed by ``os.unlink``.
    """
    if expected_sha is not None:
        flags = os.O_RDONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            rfd = os.open(path, flags)
        except FileNotFoundError:
            return MutationOutcome(ok=True, skipped=True)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return MutationOutcome(ok=False, reason="identity_mismatch")
            return MutationOutcome(ok=False, reason="changed_since_txn")
        try:
            fst = os.fstat(rfd)
            if not stat.S_ISREG(fst.st_mode) or (fst.st_dev, fst.st_ino) != expected_ident:
                return MutationOutcome(ok=False, reason="identity_mismatch")
            raw = _read_fd_all(rfd)
        finally:
            os.close(rfd)
        if hashlib.sha256(raw).hexdigest() != expected_sha:
            return MutationOutcome(ok=False, reason="changed_since_txn")

    # Final comparison immediately before os.unlink (Rule b).
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return MutationOutcome(ok=True, skipped=True)
    except OSError:
        return MutationOutcome(ok=False, reason="changed_since_txn")
    if (
        stat.S_ISLNK(st.st_mode)
        or not stat.S_ISREG(st.st_mode)
        or (st.st_dev, st.st_ino) != expected_ident
    ):
        return MutationOutcome(ok=False, reason="identity_mismatch")

    os.unlink(path)
    fsync_dir(path.parent)
    return MutationOutcome(ok=True)


@dataclass
class ApplyResult:
    status: str
    verdict: str | None = None
    rule_results: list[dict[str, str]] = field(default_factory=list)
    audit_path: str | None = None
    message: str | None = None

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
        return data


_THREAD_LOCKS = threading.local()


def _held_vault_locks() -> set[str]:
    held = getattr(_THREAD_LOCKS, "held", None)
    if held is None:
        held = set()
        _THREAD_LOCKS.held = held
    return held


@contextmanager
def _vault_apply_lock(root: Path) -> Iterator[None]:
    """Acquire an exclusive per-vault flock. Must be called ONLY in public entry points."""
    vault_root = Path(root).resolve()
    check_control_tree(vault_root)
    lock_dir = require_control_dir(vault_root, "locks", create=True)
    lock_path = lock_dir / "apply.lock"
    lock_key = lock_path.resolve().as_posix()
    held = _held_vault_locks()
    if lock_key in held:
        raise ValidateRuntimeError("vault_lock_already_held")
    try:
        st = os.lstat(lock_path)
    except FileNotFoundError:
        st = None
    if st is not None:
        if stat.S_ISLNK(st.st_mode):
            raise ValidateInputError(
                "control_tree_unsafe:.octopus-kb/locks/apply.lock "
                "(control_dir_symlink:.octopus-kb/locks/apply.lock)"
            )
        if not stat.S_ISREG(st.st_mode):
            raise ValidateInputError("control_tree_unsafe:.octopus-kb/locks/apply.lock")
        if st.st_nlink > 1:
            raise ValidateInputError("control_tree_unsafe:.octopus-kb/locks/apply.lock:hardlink")
    flags = os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(lock_path, flags, 0o666)
    except OSError as exc:
        raise ValidateInputError(
            "control_tree_unsafe:.octopus-kb/locks/apply.lock "
            "(control_dir_symlink:.octopus-kb/locks/apply.lock)"
        ) from exc
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise ValidateInputError("control_tree_unsafe:.octopus-kb/locks/apply.lock")
        if fst.st_nlink > 1:
            raise ValidateInputError("control_tree_unsafe:.octopus-kb/locks/apply.lock:hardlink")
        fcntl.flock(fd, fcntl.LOCK_EX)
        held.add(lock_key)
        try:
            check_control_tree(vault_root)
            yield
        finally:
            held.discard(lock_key)
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _assert_no_symlinks_under(root: Path, directory: Path) -> None:
    vault_real = root.resolve()
    stack = [directory]
    while stack:
        current = stack.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                entry_path = Path(entry.path)
                if entry.is_symlink():
                    try:
                        rel = entry_path.relative_to(vault_real).as_posix()
                    except ValueError:
                        rel = entry_path.as_posix()
                    raise ValidateInputError(
                        f"control_tree_unsafe:{rel} (control_dir_symlink:{rel})"
                    )
                if entry.is_dir(follow_symlinks=False):
                    stack.append(entry_path)


def _safe_rmtree_control_dir(root: Path, *parts: str) -> None:
    target = require_control_dir(root, *parts, create=False)
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        rel = "/".join((".octopus-kb", *parts))
        raise ValidateInputError(f"control_tree_unsafe:{rel} (control_dir_symlink:{rel})")
    _assert_no_symlinks_under(root, target)
    shutil.rmtree(target)


def _write_bytes_fsync(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(path, data)


def _fsync_tree_dirs(root_dir: Path) -> None:
    if not root_dir.is_dir():
        return
    dirs = [root_dir, *(p for p in root_dir.rglob("*") if p.is_dir() and not p.is_symlink())]
    for directory in sorted(dirs, key=lambda p: len(p.parts), reverse=True):
        fsync_dir(directory)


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
) -> ApplyResult:
    """Execute staged prepare, backup, audit-first commit, and cleanup under the vault lock."""
    try:
        txn_root = require_control_dir(root, "txn", create=True, sync_parent=True)
        check_casefold_dir_collision(txn_root, proposal_id)
        txn_dir = require_control_dir(root, "txn", proposal_id, create=False)
        if txn_dir.exists():
            require_control_dir(root, "txn", proposal_id, "backup", create=False)
            require_control_dir(root, "txn", proposal_id, "new", create=False)
            _safe_rmtree_control_dir(root, "txn", proposal_id)
        txn_dir = require_control_dir(root, "txn", proposal_id, create=True, sync_parent=True)
        backup_dir = require_control_dir(root, "txn", proposal_id, "backup", create=True, sync_parent=True)
        new_dir = require_control_dir(root, "txn", proposal_id, "new", create=True, sync_parent=True)

        try:
            prepared = store.prepare_ops(ops)
        except FrontmatterNotRoundTrippableError:
            _safe_rmtree_control_dir(root, "txn", proposal_id)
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
        file_hashes: dict[str, dict[str, str | None]] = {}
        for rel_path, content in prepared.content_by_path.items():
            staged_bytes = content.encode("utf-8")
            after_sha = hashlib.sha256(staged_bytes).hexdigest()
            snap = prepared.snapshots.get(rel_path)
            if snap is not None and snap.exists and snap.raw_bytes is not None:
                before_sha: str | None = snap.before_sha256
                backup_target = backup_dir / rel_path
                _write_bytes_fsync(backup_target, snap.raw_bytes)
            else:
                before_sha = None
            file_hashes[rel_path] = {
                "before_sha256": before_sha,
                "after_sha256": after_sha,
            }
            staged_target = new_dir / rel_path
            _write_bytes_fsync(staged_target, staged_bytes)

        if introduces_severe_lint(root, prepared.content_by_path):
            _safe_rmtree_control_dir(root, "txn", proposal_id)
            write_decision(
                root,
                "rejections",
                proposal,
                [],
                status="rejected_post_lint",
                reason="post-apply lint failed",
            )
            return ApplyResult(status="rejected_post_lint", verdict=verdict_final)

        # Durability order (F4): fsync backup/staged dirs, txn/, .octopus-kb/, and audit/ before any target changes.
        _fsync_tree_dirs(txn_dir)
        fsync_dir(txn_root)
        fsync_dir(txn_root.parent)

        ledger = {
            "created": sorted(created),
            "modified": sorted(modified),
            "staging_path": txn_dir.relative_to(root).as_posix(),
            "file_hashes": file_hashes,
        }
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

        audit.mark_applied(audit_path, audit.vault_markdown_sha(root))
        record_apply(root, proposal_id, authority, "applied", attempt=attempt_num)
        _safe_rmtree_control_dir(root, "txn", proposal_id)
        fsync_dir(txn_root)
        return ApplyResult(
            status="applied",
            verdict=verdict_final,
            audit_path=_rel(audit_path, root),
        )
    except (ValidateInputError, ValidateRuntimeError):
        raise
    except Exception as exc:
        raise ValidateRuntimeError(str(exc)) from exc


def recover_locked(
    root: Path,
    proposal_id: str,
    *,
    force_legacy: bool = False,
    check_hashes: Callable[..., str | None] | None = None,
) -> ApplyResult:
    """Recover a pending proposal transaction under the vault lock."""
    audit_path = audit.find_entry(root, proposal_id)
    if audit_path is None:
        return ApplyResult(status="nothing_to_recover")
    entry = _read_json(audit_path)
    status = entry.get("status")
    if status == "applied":
        return ApplyResult(status="already_applied", audit_path=_rel(audit_path, root))
    if status == "rolled_back":
        return ApplyResult(status="already_rolled_back", audit_path=_rel(audit_path, root))
    if status != "pending":
        return ApplyResult(status="nothing_to_recover", audit_path=_rel(audit_path, root))

    txn_dir, is_legacy_dir = _resolve_recovery_txn_dir(root, proposal_id, entry.get("staging_path"))
    backup = txn_dir / "backup"

    modified = entry.get("modified", [])
    created = entry.get("created", [])
    if not isinstance(modified, list) or not isinstance(created, list):
        raise ValidateInputError("invalid_ledger_path")
    _validate_recovery_paths(root, txn_dir, modified, created)

    is_legacy_audit = audit.is_legacy_filename(audit_path)
    has_file_hashes_field = "file_hashes" in entry
    raw_hashes = entry.get("file_hashes")
    created_inodes = entry.get("created_inodes")

    if not has_file_hashes_field:
        if not is_legacy_audit:
            raise ValidateRuntimeError(f"audit_malformed:{audit_path.name}")
        if not force_legacy:
            return ApplyResult(
                status="recovery_refused",
                audit_path=_rel(audit_path, root),
                message="recovery_refused:legacy_ledger_requires_force_legacy",
            )
        for rel_path in modified:
            source = backup / rel_path
            try:
                st = os.lstat(source)
            except OSError:
                return ApplyResult(
                    status="recovery_refused",
                    audit_path=_rel(audit_path, root),
                    message=f"recovery_refused:{rel_path}:backup_missing_or_corrupt",
                )
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                return ApplyResult(
                    status="recovery_refused",
                    audit_path=_rel(audit_path, root),
                    message=f"recovery_refused:{rel_path}:backup_missing_or_corrupt",
                )
        has_hashes = False
    else:
        if not _has_valid_file_hashes(raw_hashes, modified, created):
            raise ValidateRuntimeError(f"audit_malformed:{audit_path.name}")
        assert isinstance(raw_hashes, dict)
        checker = check_hashes or _check_recovery_hashes
        refusal = checker(root, backup, modified, created, raw_hashes, created_inodes)
        if refusal is not None:
            return ApplyResult(
                status="recovery_refused",
                audit_path=_rel(audit_path, root),
                message=refusal,
            )
        has_hashes = True

    touched_dirs: set[Path] = set()
    root_resolved = root.resolve()

    def _record_target_dirs(path: Path) -> None:
        parent = path.resolve().parent
        while parent != root_resolved and parent.is_relative_to(root_resolved):
            touched_dirs.add(parent)
            parent = parent.parent

    try:
        for rel_path in modified:
            source = backup / rel_path
            destination = root / rel_path
            if has_hashes:
                assert isinstance(raw_hashes, dict)
                before_sha = raw_hashes[rel_path]["before_sha256"]
                after_sha = raw_hashes[rel_path]["after_sha256"]
                read_res = _read_regular_nofollow(destination)
                if read_res is None:
                    return ApplyResult(
                        status="recovery_refused",
                        audit_path=_rel(audit_path, root),
                        message=f"recovery_refused:{rel_path}:changed_since_txn",
                    )
                _, cur_bytes = read_res
                now_sha = hashlib.sha256(cur_bytes).hexdigest()
                if now_sha == before_sha:
                    continue
                if now_sha != after_sha:
                    return ApplyResult(
                        status="recovery_refused",
                        audit_path=_rel(audit_path, root),
                        message=f"recovery_refused:{rel_path}:changed_since_txn",
                    )
                backup_res = _read_regular_nofollow(source)
                if backup_res is None:
                    return ApplyResult(
                        status="recovery_refused",
                        audit_path=_rel(audit_path, root),
                        message=f"recovery_refused:{rel_path}:backup_missing_or_corrupt",
                    )
                _, backup_bytes = backup_res
                if hashlib.sha256(backup_bytes).hexdigest() != before_sha:
                    return ApplyResult(
                        status="recovery_refused",
                        audit_path=_rel(audit_path, root),
                        message=f"recovery_refused:{rel_path}:backup_missing_or_corrupt",
                    )
                outcome = guarded_replace(destination, after_sha, backup_bytes)
                if not outcome.ok:
                    return ApplyResult(
                        status="recovery_refused",
                        audit_path=_rel(audit_path, root),
                        message=f"recovery_refused:{rel_path}:changed_since_txn",
                    )
            else:
                backup_bytes = source.read_bytes()
                guarded_replace(destination, _LEGACY_UNCHECKED, backup_bytes)
            _record_target_dirs(destination)

        for rel_path in created:
            destination = root / rel_path
            if has_hashes:
                assert isinstance(raw_hashes, dict)
                ident = _recorded_created_ident(rel_path, created_inodes)
                try:
                    os.lstat(destination)
                except FileNotFoundError:
                    continue
                except OSError:
                    return ApplyResult(
                        status="recovery_refused",
                        audit_path=_rel(audit_path, root),
                        message=f"recovery_refused:{rel_path}:changed_since_txn",
                    )
                if ident is None:
                    return ApplyResult(
                        status="recovery_refused",
                        audit_path=_rel(audit_path, root),
                        message=f"recovery_refused:{rel_path}:changed_since_txn",
                    )
                outcome = guarded_unlink(
                    destination,
                    ident,
                    expected_sha=raw_hashes[rel_path]["after_sha256"],
                )
                if not outcome.ok:
                    return ApplyResult(
                        status="recovery_refused",
                        audit_path=_rel(audit_path, root),
                        message=f"recovery_refused:{rel_path}:changed_since_txn",
                    )
                if not outcome.skipped:
                    _record_target_dirs(destination)
            else:
                try:
                    dest_st = os.lstat(destination)
                except FileNotFoundError:
                    continue
                if not stat.S_ISLNK(dest_st.st_mode) and stat.S_ISREG(dest_st.st_mode):
                    outcome = guarded_unlink(destination, (dest_st.st_dev, dest_st.st_ino))
                    if outcome.ok and not outcome.skipped:
                        _record_target_dirs(destination)

        # Durability (B12): fsync all restored/cleaned target dirs before marking rolled_back and removing backups.
        for directory in sorted(touched_dirs, key=lambda p: len(p.parts), reverse=True):
            fsync_dir(directory)

        audit.mark_rolled_back(audit_path)

        if is_legacy_dir:
            for child_name in ("backup", "new"):
                _safe_rmtree_control_dir(root, "staging", proposal_id, child_name)
            if txn_dir.is_dir():
                fsync_dir(txn_dir)
        else:
            _safe_rmtree_control_dir(root, "txn", proposal_id)
            if txn_dir.parent.is_dir():
                fsync_dir(txn_dir.parent)
    except (ValidateInputError, ValidateRuntimeError):
        raise
    except Exception as exc:
        raise ValidateRuntimeError(str(exc)) from exc

    return ApplyResult(status="rolled_back", audit_path=_rel(audit_path, root))


def _path_write_boundary_error(vault: Path, target: str) -> str | None:
    if not isinstance(target, str) or not target:
        return f"operation target is invalid: {target!r}"
    try:
        contained_destination(vault, target)
    except VaultRootError as exc:
        return f"operation target rejected ({exc.reason}): {target}"
    return None


def _resolve_recovery_txn_dir(root: Path, proposal_id: str, raw_staging: object) -> tuple[Path, bool]:
    expected_txn = f".octopus-kb/txn/{proposal_id}"
    expected_legacy = f".octopus-kb/staging/{proposal_id}"
    if raw_staging == expected_legacy:
        is_legacy = True
        kind = "staging"
    elif raw_staging == expected_txn:
        is_legacy = False
        kind = "txn"
    else:
        raise ValidateInputError(f"invalid_staging_path: {raw_staging!r}")

    base = require_control_dir(root, kind, create=False)
    check_casefold_dir_collision(base, proposal_id)
    txn_dir = require_control_dir(root, kind, proposal_id, create=False)
    backup_dir = require_control_dir(root, kind, proposal_id, "backup", create=False)
    new_dir = require_control_dir(root, kind, proposal_id, "new", create=False)
    if is_legacy:
        if backup_dir.is_dir():
            _assert_no_symlinks_under(root, backup_dir)
        if new_dir.is_dir():
            _assert_no_symlinks_under(root, new_dir)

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
) -> None:
    root_resolved = root.resolve()
    backup_resolved = (txn_dir / "backup").resolve()
    for rel_path in [*modified, *created]:
        if not isinstance(rel_path, str):
            raise ValidateInputError(f"invalid_ledger_path: {rel_path!r}")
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


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and bool(_SHA256_RE.fullmatch(value))


def _has_valid_file_hashes(
    raw_hashes: object,
    modified: list[str],
    created: list[str],
) -> bool:
    if not isinstance(raw_hashes, dict):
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


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _recorded_created_ident(
    rel_path: str,
    created_inodes: object,
) -> tuple[int, int] | None:
    if not isinstance(created_inodes, dict):
        return None
    info = created_inodes.get(rel_path)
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


def _matches_created_inode(
    st: os.stat_result,
    rel_path: str,
    created_inodes: object,
) -> bool:
    ident = _recorded_created_ident(rel_path, created_inodes)
    return ident is not None and (st.st_dev, st.st_ino) == ident


def _check_recovery_hashes(
    root: Path,
    backup: Path,
    modified: list[str],
    created: list[str],
    file_hashes: dict[str, dict[str, str | None]],
    created_inodes: object = None,
) -> str | None:
    for rel_path in modified:
        dest = root / rel_path
        try:
            dest_st = os.lstat(dest)
        except OSError:
            return f"recovery_refused:{rel_path}:changed_since_txn"
        if stat.S_ISLNK(dest_st.st_mode) or not stat.S_ISREG(dest_st.st_mode):
            return f"recovery_refused:{rel_path}:changed_since_txn"
        current_sha = _sha256_file(dest)
        before_sha = file_hashes[rel_path]["before_sha256"]
        after_sha = file_hashes[rel_path]["after_sha256"]
        if current_sha == before_sha:
            continue
        if current_sha != after_sha:
            return f"recovery_refused:{rel_path}:changed_since_txn"
        source = backup / rel_path
        try:
            src_st = os.lstat(source)
        except OSError:
            return f"recovery_refused:{rel_path}:backup_missing_or_corrupt"
        if (
            stat.S_ISLNK(src_st.st_mode)
            or not stat.S_ISREG(src_st.st_mode)
            or _sha256_file(source) != before_sha
        ):
            return f"recovery_refused:{rel_path}:backup_missing_or_corrupt"
    for rel_path in created:
        dest = root / rel_path
        try:
            dest_st = os.lstat(dest)
        except FileNotFoundError:
            continue
        except OSError:
            return f"recovery_refused:{rel_path}:changed_since_txn"
        if stat.S_ISLNK(dest_st.st_mode) or not stat.S_ISREG(dest_st.st_mode):
            return f"recovery_refused:{rel_path}:changed_since_txn"
        if not _matches_created_inode(dest_st, rel_path, created_inodes):
            return f"recovery_refused:{rel_path}:changed_since_txn"
        current_sha = _sha256_file(dest)
        after_sha = file_hashes[rel_path]["after_sha256"]
        if current_sha != after_sha:
            return f"recovery_refused:{rel_path}:changed_since_txn"
    return None


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _rel(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()
