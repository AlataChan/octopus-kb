"""Validate, staged-apply, and recover proposal changes."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from importlib.resources import files
from pathlib import Path, PurePosixPath
from typing import Any, Iterator

from octopus_kb_compound import audit
from octopus_kb_compound.adapters.obsidian.store import (
    FrontmatterNotRoundTrippableError,
    ObsidianStore,
    read_utf8_raw,
    safe_add_alias_render,
)
from octopus_kb_compound.canonical import _canonical_pages_by_key
from octopus_kb_compound.ckr.operations import operations_from_proposal
from octopus_kb_compound.frontmatter import parse_document
from octopus_kb_compound.lint import lint_pages
from octopus_kb_compound.models import LintFinding, PageRecord
from octopus_kb_compound.lineage import (
    assess_lineage,
    canonicalize_sources,
    is_parser_managed,
    record_apply,
)
from octopus_kb_compound.proposals import (
    ValidateInputError,
    ValidateRuntimeError,
    safe_proposal_id,
)
from octopus_kb_compound.resolver import (
    VaultRootError,
    atomic_write_bytes,
    check_casefold_dir_collision,
    contained_destination,
    contained_leaf,
    fsync_dir,
    require_control_dir,
    require_inside,
    resolve_vault,
)
from octopus_kb_compound.validators.declarative import (
    VaultState,
    Verdict,
    evaluate_chain,
    load_rules,
)


SEVERE_LINT_CODES = {
    "SCHEMA_MISSING_FIELD",
    "SCHEMA_INVALID_FIELD",
    "SCHEMA_INVALID_CONDITIONAL",
    "BROKEN_LINK",
    "DUPLICATE_CANONICAL_PAGE",
    "CANONICAL_ALIAS_COLLISION",
    "ALIAS_COLLISION",
}


_SHA256_RE = re.compile(r"[0-9a-f]{64}")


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
    lock_dir = require_control_dir(root, "locks", create=True)
    lock_path = lock_dir / "apply.lock"
    lock_key = lock_path.resolve().as_posix()
    held = _held_vault_locks()
    if lock_key in held:
        raise ValidateRuntimeError("vault_lock_already_held")
    try:
        st = os.lstat(lock_path)
    except FileNotFoundError:
        st = None
    if st is not None and (stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode)):
        raise ValidateInputError("control_dir_symlink:.octopus-kb/locks/apply.lock")
    flags = os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(lock_path, flags, 0o666)
    except OSError as exc:
        raise ValidateInputError("control_dir_symlink:.octopus-kb/locks/apply.lock") from exc
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        held.add(lock_key)
        try:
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
                    raise ValidateInputError(f"control_dir_symlink:{rel}")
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
        raise ValidateInputError(f"control_dir_symlink:{rel}")
    _assert_no_symlinks_under(root, target)
    shutil.rmtree(target)


def _write_bytes_fsync(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def _fsync_tree_dirs(root_dir: Path) -> None:
    if not root_dir.is_dir():
        return
    dirs = [root_dir, *(p for p in root_dir.rglob("*") if p.is_dir() and not p.is_symlink())]
    for directory in sorted(dirs, key=lambda p: len(p.parts), reverse=True):
        fsync_dir(directory)


def validate_proposal_file(
    proposal_path: Path | str,
    vault: Path | str,
    *,
    apply: bool = False,
    override: dict[str, list[str]] | None = None,
    approval: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> ApplyResult:
    root = resolve_vault(vault)
    path = require_inside(root, proposal_path)
    if not root.exists() or not root.is_dir():
        raise ValidateInputError(f"Vault is not a directory: {root}")
    if not path.exists() or not path.is_file():
        raise ValidateInputError(f"Proposal file does not exist: {path}")

    raw_bytes = path.read_bytes()
    try:
        proposal = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidateInputError(f"Invalid proposal JSON: {exc}") from exc
    if not isinstance(proposal, dict):
        _write_decision(
            root,
            "rejections",
            {"raw": None},
            [],
            status="rejected",
            reason="invalid_proposal_id",
            raw_bytes=raw_bytes,
        )
        raise ValidateInputError("invalid_proposal_id")
    try:
        proposal_id = safe_proposal_id(proposal.get("id"))
    except ValidateInputError:
        _write_decision(
            root,
            "rejections",
            proposal,
            [],
            status="rejected",
            reason="invalid_proposal_id",
            raw_bytes=raw_bytes,
        )
        raise

    if apply:
        with _vault_apply_lock(root):
            return _validate_proposal_unlocked(
                root,
                proposal,
                proposal_id,
                apply=True,
                override=override,
                approval=approval,
                now=now,
            )
    return _validate_proposal_unlocked(
        root,
        proposal,
        proposal_id,
        apply=False,
        override=override,
        approval=approval,
        now=now,
    )


def _validate_proposal_unlocked(
    root: Path,
    proposal: dict[str, Any],
    proposal_id: str,
    *,
    apply: bool,
    override: dict[str, list[str]] | None,
    approval: dict[str, Any] | None,
    now: datetime | None,
) -> ApplyResult:
    if apply:
        return _apply_locked(
            root,
            proposal,
            override=override,
            approval=approval,
            now=now,
            from_validate=True,
        )

    existing_audit = audit.find_entry(root, proposal_id)
    if existing_audit is not None:
        entry = _read_json(existing_audit)
        status = entry.get("status")
        if status == "applied":
            return ApplyResult(status="already_applied", audit_path=_rel(existing_audit, root))
        if status == "pending":
            raise ValidateInputError(f"pending audit exists; run kb recover {proposal_id} first")

    rules = load_rules(_builtins_rules_path())
    verdict = evaluate_chain(proposal, _build_vault_state(root), rules)
    rule_results = _rule_results_to_dicts(verdict)
    if verdict.final == "reject":
        _write_decision(root, "rejections", proposal, rule_results, status="rejected")
        return ApplyResult(status="rejected", verdict=verdict.final, rule_results=rule_results)
    if verdict.final == "defer":
        _write_decision(root, "inbox", proposal, rule_results, status="deferred")
        return ApplyResult(status="deferred", verdict=verdict.final, rule_results=rule_results)
    if not _add_alias_ops_round_trippable(root, proposal):
        _write_decision(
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
    return ApplyResult(status=verdict.final, verdict=verdict.final, rule_results=rule_results)


def apply_proposal(
    vault: Path | str,
    proposal: dict[str, Any],
    *,
    verdict: Verdict | None = None,
    override: dict[str, list[str]] | None = None,
    approval: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> ApplyResult:
    safe_proposal_id(proposal.get("id"))
    root = Path(vault)
    with _vault_apply_lock(root):
        return _apply_locked(
            root,
            proposal,
            verdict=verdict,
            override=override,
            approval=approval,
            now=now,
        )


def _apply_locked(
    root: Path,
    proposal: dict[str, Any],
    *,
    verdict: Verdict | None = None,
    override: dict[str, list[str]] | None = None,
    approval: dict[str, Any] | None = None,
    now: datetime | None = None,
    human_override: bool = False,
    from_validate: bool = False,
) -> ApplyResult:
    proposal_id = safe_proposal_id(proposal.get("id"))

    existing_audit = audit.find_entry(root, proposal_id)
    attempt_num = 1
    if existing_audit is not None:
        entry = _read_json(existing_audit)
        status = entry.get("status")
        if status == "applied":
            return ApplyResult(status="already_applied", audit_path=_rel(existing_audit, root))
        if status == "pending":
            raise ValidateInputError(f"pending audit exists; run kb recover {proposal_id} first")
        if status == "rolled_back":
            attempt_num = audit.entry_attempt(existing_audit) + 1
        else:
            raise ValidateInputError(f"unexpected audit status {status!r} for proposal {proposal_id}")

    allow_override = human_override
    allowed_override_ids: set[str] | None = None
    if (
        not allow_override
        and verdict is not None
        and isinstance(override, dict)
        and isinstance(override.get("overridden_rules"), list)
        and override["overridden_rules"]
        and verdict.overridden_rules
    ):
        requested = {r for r in override["overridden_rules"] if isinstance(r, str)}
        if requested and requested.issubset(set(verdict.overridden_rules)):
            allow_override = True
            allowed_override_ids = requested

    rules = load_rules(_builtins_rules_path())
    evaluated = evaluate_chain(
        proposal,
        _build_vault_state(root),
        rules,
        human_override=allow_override,
        allowed_override_ids=allowed_override_ids,
    )
    rule_results = _rule_results_to_dicts(evaluated)
    if evaluated.final == "reject":
        if not from_validate:
            rejecting_ids = {r.rule_id for r in evaluated.rule_results if r.verdict == "reject"}
            if rejecting_ids & {"safety.path_escape", "safety.forbidden_area"}:
                boundary_error = _write_boundary_error(root, proposal)
                if boundary_error is not None:
                    _write_decision(
                        root,
                        "rejections",
                        proposal,
                        rule_results,
                        status="rejected_write_boundary",
                        reason=boundary_error,
                    )
                    return ApplyResult(
                        status="rejected_write_boundary",
                        verdict=evaluated.final,
                        rule_results=rule_results,
                        message=boundary_error,
                    )
        _write_decision(root, "rejections", proposal, rule_results, status="rejected")
        return ApplyResult(status="rejected", verdict=evaluated.final, rule_results=rule_results)
    if evaluated.final == "defer":
        _write_decision(root, "inbox", proposal, rule_results, status="deferred")
        return ApplyResult(status="deferred", verdict=evaluated.final, rule_results=rule_results)
    if not _add_alias_ops_round_trippable(root, proposal):
        _write_decision(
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
    verdict = evaluated
    effective_override = (
        {"overridden_rules": evaluated.overridden_rules}
        if allow_override
        else None
    )

    lineage_dir = require_control_dir(root, "lineage", create=False)
    check_casefold_dir_collision(lineage_dir, proposal_id, suffix=".json")
    canonicalize_sources(root, proposal)
    decision = assess_lineage(root, proposal, approval=approval, now=now)
    if not decision.allowed:
        record_apply(root, proposal_id, decision.authority, decision.reason, attempt=attempt_num)
        _write_decision(
            root,
            "rejections",
            proposal,
            [],
            status="rejected",
            reason=decision.reason,
            authority=decision.authority,
            outcome=decision.reason,
        )
        return ApplyResult(status="rejected", message=decision.reason)
    primary_source = proposal.get("source")
    primary_path = primary_source.get("path") if isinstance(primary_source, dict) else None
    primary_is_managed = (
        isinstance(primary_path, str)
        and bool(primary_path)
        and is_parser_managed(root, primary_path)
    )
    if not primary_is_managed:
        source_error = _unledgered_source_error(root, proposal)
        if source_error is not None:
            record_apply(root, proposal_id, decision.authority, source_error, attempt=attempt_num)
            _write_decision(
                root,
                "rejections",
                proposal,
                [],
                status="rejected",
                reason=source_error,
                authority=decision.authority,
                outcome=source_error,
            )
            return ApplyResult(
                status="rejected",
                verdict=verdict.final if verdict else None,
                message=source_error,
            )
    boundary_error = _write_boundary_error(root, proposal)
    if boundary_error is not None:
        _write_decision(root, "rejections", proposal, [], status="rejected_write_boundary", reason=boundary_error)
        return ApplyResult(status="rejected_write_boundary", verdict=verdict.final if verdict else None, message=boundary_error)

    store = ObsidianStore(root)
    ops = operations_from_proposal(proposal)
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
            _write_decision(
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
            target = root / rel_path
            staged_bytes = content.encode("utf-8")
            after_sha = hashlib.sha256(staged_bytes).hexdigest()
            if target.exists():
                before_bytes = target.read_bytes()
                before_sha: str | None = hashlib.sha256(before_bytes).hexdigest()
                backup_target = backup_dir / rel_path
                _write_bytes_fsync(backup_target, before_bytes)
            else:
                before_sha = None
            file_hashes[rel_path] = {
                "before_sha256": before_sha,
                "after_sha256": after_sha,
            }
            staged_target = new_dir / rel_path
            _write_bytes_fsync(staged_target, staged_bytes)

        if _introduces_severe_lint(root, prepared.content_by_path):
            _safe_rmtree_control_dir(root, "txn", proposal_id)
            _write_decision(root, "rejections", proposal, [], status="rejected_post_lint", reason="post-apply lint failed")
            return ApplyResult(status="rejected_post_lint", verdict=verdict.final if verdict else None)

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
            authority=decision.authority,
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
        record_apply(root, proposal_id, decision.authority, "applied", attempt=attempt_num)
        _safe_rmtree_control_dir(root, "txn", proposal_id)
        fsync_dir(txn_root)
        return ApplyResult(
            status="applied",
            verdict=verdict.final if verdict else None,
            audit_path=_rel(audit_path, root),
        )
    except (ValidateInputError, ValidateRuntimeError):
        raise
    except Exception as exc:
        raise ValidateRuntimeError(str(exc)) from exc


def recover_proposal(
    proposal_id: str,
    vault: Path | str,
    *,
    force_legacy: bool = False,
) -> ApplyResult:
    proposal_id = safe_proposal_id(proposal_id)
    root = resolve_vault(vault)
    if not root.exists() or not root.is_dir():
        raise ValidateInputError(f"Vault is not a directory: {root}")
    with _vault_apply_lock(root):
        return _recover_locked(root, proposal_id, force_legacy=force_legacy)


def _recover_locked(
    root: Path,
    proposal_id: str,
    *,
    force_legacy: bool = False,
) -> ApplyResult:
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
        refusal = _check_recovery_hashes(root, backup, modified, created, raw_hashes, created_inodes)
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
                try:
                    dest_st = os.lstat(destination)
                except OSError:
                    return ApplyResult(
                        status="recovery_refused",
                        audit_path=_rel(audit_path, root),
                        message=f"recovery_refused:{rel_path}:changed_since_txn",
                    )
                if stat.S_ISLNK(dest_st.st_mode) or not stat.S_ISREG(dest_st.st_mode):
                    return ApplyResult(
                        status="recovery_refused",
                        audit_path=_rel(audit_path, root),
                        message=f"recovery_refused:{rel_path}:changed_since_txn",
                    )
                now_sha = _sha256_file(destination)
                if now_sha == before_sha:
                    continue
                if now_sha != after_sha:
                    return ApplyResult(
                        status="recovery_refused",
                        audit_path=_rel(audit_path, root),
                        message=f"recovery_refused:{rel_path}:changed_since_txn",
                    )
                try:
                    src_st = os.lstat(source)
                except OSError:
                    return ApplyResult(
                        status="recovery_refused",
                        audit_path=_rel(audit_path, root),
                        message=f"recovery_refused:{rel_path}:backup_missing_or_corrupt",
                    )
                if stat.S_ISLNK(src_st.st_mode) or not stat.S_ISREG(src_st.st_mode):
                    return ApplyResult(
                        status="recovery_refused",
                        audit_path=_rel(audit_path, root),
                        message=f"recovery_refused:{rel_path}:backup_missing_or_corrupt",
                    )
                backup_bytes = source.read_bytes()
                if hashlib.sha256(backup_bytes).hexdigest() != before_sha:
                    return ApplyResult(
                        status="recovery_refused",
                        audit_path=_rel(audit_path, root),
                        message=f"recovery_refused:{rel_path}:backup_missing_or_corrupt",
                    )
            else:
                backup_bytes = source.read_bytes()
            destination.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(destination, backup_bytes)
            _record_target_dirs(destination)

        for rel_path in created:
            destination = root / rel_path
            if has_hashes:
                assert isinstance(raw_hashes, dict)
                try:
                    dest_st = os.lstat(destination)
                except FileNotFoundError:
                    continue
                except OSError:
                    return ApplyResult(
                        status="recovery_refused",
                        audit_path=_rel(audit_path, root),
                        message=f"recovery_refused:{rel_path}:changed_since_txn",
                    )
                if (
                    stat.S_ISLNK(dest_st.st_mode)
                    or not stat.S_ISREG(dest_st.st_mode)
                    or not _matches_created_inode(dest_st, rel_path, created_inodes)
                    or _sha256_file(destination) != raw_hashes[rel_path]["after_sha256"]
                ):
                    return ApplyResult(
                        status="recovery_refused",
                        audit_path=_rel(audit_path, root),
                        message=f"recovery_refused:{rel_path}:changed_since_txn",
                    )
                destination.unlink()
                _record_target_dirs(destination)
            else:
                try:
                    dest_st = os.lstat(destination)
                except FileNotFoundError:
                    continue
                if not stat.S_ISLNK(dest_st.st_mode) and stat.S_ISREG(dest_st.st_mode):
                    destination.unlink(missing_ok=True)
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


def _add_alias_ops_round_trippable(root: Path, proposal: dict[str, Any]) -> bool:
    simulated: dict[str, str] = {}
    for op in proposal.get("operations") or []:
        if not isinstance(op, dict) or op.get("op") != "add_alias":
            continue
        target = op.get("target_page")
        alias = op.get("alias")
        if not isinstance(target, str) or not isinstance(alias, str):
            continue
        try:
            dest = contained_destination(root, target)
        except VaultRootError:
            continue
        if target in simulated:
            current = simulated[target]
        else:
            if not dest.is_file():
                continue
            try:
                current = read_utf8_raw(dest)
            except FrontmatterNotRoundTrippableError:
                return False
        try:
            simulated[target] = safe_add_alias_render(current, alias)
        except FrontmatterNotRoundTrippableError:
            return False
    return True


def _build_vault_state(vault: Path) -> VaultState:
    pages = ObsidianStore(vault).list_page_records()
    canonical_keys = set(_canonical_pages_by_key(pages))
    page_titles = {page.title for page in pages}
    existing_paths = frozenset(page.path for page in pages)
    return VaultState(
        canonical_keys=canonical_keys,
        page_titles=page_titles,
        vault_root=vault.resolve(),
        existing_paths=existing_paths,
    )


def _introduces_severe_lint(vault: Path, staged_content: dict[str, str]) -> bool:
    before = _severe_lint_signature(lint_pages(ObsidianStore(vault).list_page_records()))
    after_pages = _overlay_pages(vault, staged_content)
    after = _severe_lint_signature(lint_pages(after_pages))
    return bool(after - before)


def _overlay_pages(vault: Path, staged_content: dict[str, str]):
    pages = ObsidianStore(vault).list_page_records()
    replaced = set(staged_content)
    result = [page for page in pages if page.path not in replaced]
    for rel_path, content in staged_content.items():
        frontmatter, body = parse_document(content)
        title = str(frontmatter.get("title") or Path(rel_path).stem)
        result.append(PageRecord(rel_path, title, body, frontmatter))
    return sorted(result, key=lambda page: page.path)


def _severe_lint_signature(findings: list[LintFinding]) -> set[tuple[str, str, str]]:
    return {
        (finding.code, finding.path, finding.message)
        for finding in findings
        if finding.code in SEVERE_LINT_CODES
    }


def _unledgered_source_error(root: Path, proposal: dict[str, Any]) -> str | None:
    source = proposal.get("source")
    if not isinstance(source, dict):
        return "source_missing"
    raw_path = source.get("path")
    expected_sha = source.get("sha256")
    if not isinstance(raw_path, str) or not raw_path:
        return "source_missing"
    try:
        candidate = require_inside(root, raw_path)
        real_target = contained_leaf(root, candidate)
    except VaultRootError:
        return "source_missing"
    if not real_target.is_file():
        return "source_missing"
    try:
        actual_sha = hashlib.sha256(real_target.read_bytes()).hexdigest()
    except OSError:
        return "source_missing"
    if not isinstance(expected_sha, str) or actual_sha.lower() != expected_sha.lower():
        return "source_changed"
    return None


def _path_write_boundary_error(vault: Path, target: str) -> str | None:
    if not isinstance(target, str) or not target:
        return f"operation target is invalid: {target!r}"
    try:
        contained_destination(vault, target)
    except VaultRootError as exc:
        return f"operation target rejected ({exc.reason}): {target}"
    return None


def _write_boundary_error(vault: Path, proposal: dict[str, Any]) -> str | None:
    for op in proposal.get("operations", []):
        target = _op_target(op)
        if not target:
            continue
        err = _path_write_boundary_error(vault, target)
        if err is not None:
            return err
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
    require_control_dir(root, kind, proposal_id, "backup", create=False)
    require_control_dir(root, kind, proposal_id, "new", create=False)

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


def _matches_created_inode(
    st: os.stat_result,
    rel_path: str,
    created_inodes: object,
) -> bool:
    if not isinstance(created_inodes, dict):
        return False
    info = created_inodes.get(rel_path)
    if not isinstance(info, dict):
        return False
    rec_dev = info.get("st_dev")
    rec_ino = info.get("st_ino")
    if (
        isinstance(rec_dev, bool)
        or not isinstance(rec_dev, int)
        or isinstance(rec_ino, bool)
        or not isinstance(rec_ino, int)
    ):
        return False
    return st.st_dev == rec_dev and st.st_ino == rec_ino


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


def _op_target(op: dict[str, Any]) -> str | None:
    target = op.get("path") or op.get("target_page")
    return target if isinstance(target, str) else None


def _write_decision(
    vault: Path,
    directory: str,
    proposal: dict[str, Any],
    rule_results: list[dict[str, str]],
    *,
    status: str,
    reason: str | None = None,
    authority: dict[str, Any] | None = None,
    outcome: str | None = None,
    raw_bytes: bytes | None = None,
) -> Path:
    decision_dir = require_control_dir(vault, directory, create=True)
    try:
        proposal_id = safe_proposal_id(proposal.get("id"))
        check_casefold_dir_collision(decision_dir, proposal_id, suffix=".json")
        filename = f"{proposal_id}.json"
    except ValidateInputError as exc:
        if exc.args and exc.args[0] == "proposal_id_casefold_collision":
            raise
        if directory != "rejections":
            raise
        digest_source = (
            raw_bytes
            if raw_bytes is not None
            else json.dumps(proposal, sort_keys=True).encode("utf-8")
        )
        digest = hashlib.sha256(digest_source).hexdigest()[:16]
        filename = f"invalid-{digest}.json"
    target = decision_dir / filename
    payload = dict(proposal)
    payload["decision_status"] = status
    if rule_results:
        payload["rule_results"] = rule_results
        payload["rule_id"] = rule_results[0]["rule_id"]
        payload["reason"] = rule_results[0]["reason"]
    elif reason is not None:
        payload["reason"] = reason
    if authority is not None:
        payload["authority"] = authority
    if outcome is not None:
        payload["outcome"] = outcome
    raw_payload = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    atomic_write_bytes(target, raw_payload)
    return target


def _rule_results_to_dicts(verdict: Verdict) -> list[dict[str, str]]:
    return [
        {"rule_id": result.rule_id, "verdict": result.verdict, "reason": result.reason}
        for result in verdict.rule_results
    ]


def _builtins_rules_path():
    return files("octopus_kb_compound").joinpath("validators", "builtins.yaml")


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _rel(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()
