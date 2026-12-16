"""Human exception inbox for deferred proposals."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from octopus_kb_compound import audit
from octopus_kb_compound.apply import (
    ApplyResult,
    ValidateInputError,
    ValidateRuntimeError,
    _apply_locked,
    _build_vault_state,
    _load_vault_rules,
    _rule_results_to_dicts,
    _vault_apply_lock,
    preflight,
    read_only_audit_state,
)
from octopus_kb_compound.proposals import safe_proposal_id
from octopus_kb_compound.resolver import (
    atomic_write_bytes,
    check_casefold_dir_collision,
    check_control_tree,
    fsync_dir,
    require_control_dir,
    resolve_vault,
)
from octopus_kb_compound.txn import require_no_open_transaction
from octopus_kb_compound.validators.declarative import evaluate_chain


_INBOX_ANNOTATION_KEYS = (
    "decision_status",
    "rule_results",
    "rule_id",
    "reason",
    "authority",
    "outcome",
    "last_attempt",
)


def _is_deferred_request(data: dict[str, Any], filename_stem: str = "") -> bool:
    if data.get("kind") == "deferred_request":
        return True
    ident = str(data.get("id") or filename_stem)
    if ident.startswith("deferred-"):
        return True
    source = data.get("source")
    if isinstance(source, dict) and source.get("kind") == "propose":
        return True
    return False


def _strip_annotations(raw_record: dict[str, Any]) -> dict[str, Any]:
    proposal = dict(raw_record)
    for key in _INBOX_ANNOTATION_KEYS:
        proposal.pop(key, None)
    return proposal


def list_inbox(vault: Path | str) -> dict[str, Any]:
    root = _require_vault(vault)
    inbox_dir = _inbox_dir(root, create=False)
    deferred = []
    if inbox_dir.is_dir():
        try:
            with os.scandir(inbox_dir) as it:
                entries = sorted(it, key=lambda item: item.name)
        except FileNotFoundError:
            entries = []
        except OSError as exc:
            raise ValidateRuntimeError(str(exc)) from exc
        for entry in entries:
            if not entry.name.casefold().endswith(".json"):
                continue
            path = Path(entry.path)
            try:
                st = os.lstat(path)
            except OSError as exc:
                raise ValidateRuntimeError(str(exc)) from exc
            if stat.S_ISLNK(st.st_mode):
                raise ValidateInputError(f"control_dir_symlink:.octopus-kb/inbox/{path.name}")
            try:
                proposal = _read_json(path)
            except OSError as exc:
                raise ValidateRuntimeError(str(exc)) from exc
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValidateInputError(f"Invalid inbox proposal JSON: {exc}") from exc
            kind = "deferred_request" if _is_deferred_request(proposal, path.stem) else "proposal"
            deferred.append(
                {
                    "id": proposal.get("id"),
                    "kind": kind,
                    "created_at": proposal.get("created_at"),
                    "reason": proposal.get("reason"),
                    "operations": len(proposal.get("operations", [])),
                    "source": proposal.get("source"),
                }
            )
    try:
        open_txn = audit.find_open_transaction(root)
    except (ValidateInputError, ValidateRuntimeError):
        raise
    except OSError as exc:
        raise ValidateRuntimeError(str(exc)) from exc
    result: dict[str, Any] = {"deferred": deferred, "count": len(deferred)}
    if open_txn is not None:
        result["open_transaction"] = open_txn
    return result


def review_inbox(
    vault: Path | str,
    proposal_id: str,
    *,
    approval: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    proposal_id = safe_proposal_id(proposal_id)
    root = _require_vault(vault)
    check_control_tree(root)
    open_txn, audit_result = read_only_audit_state(root, proposal_id)
    if open_txn is not None:
        oid = open_txn["proposal_id"]
        if open_txn.get("status") == "orphan":
            msg = f"orphan_transaction:{oid} (see docs/recovery.md)"
        elif open_txn.get("status") == "legacy_txn_ambiguous":
            msg = f"legacy_txn_ambiguous:{oid} (see docs/recovery.md)"
        else:
            msg = (
                f"vault_has_open_transaction:{oid} "
                f"(status={open_txn['status']}; run {audit.format_recover_cmd(root, oid)} first)"
            )
        return {
            "proposal_id": proposal_id,
            "current_verdict": "blocked",
            "status": "blocked_open_transaction",
            "message": msg,
            "open_transaction": open_txn,
            "rule_results": [],
            "preflight": {
                "status": "blocked_open_transaction",
                "message": msg,
                "open_transaction": open_txn,
            },
        }
    raw_record, inbox_path = _read_inbox_record(root, proposal_id)
    if _is_deferred_request(raw_record, inbox_path.stem):
        return {
            "proposal_id": proposal_id,
            "kind": "deferred_request",
            "current_verdict": "defer",
            "status": "deferred",
            "reason": raw_record.get("reason"),
            "rule_results": [],
        }
    if audit_result is not None:
        audit_dict = audit_result.to_dict()
        out: dict[str, Any] = {
            "proposal_id": proposal_id,
            "current_verdict": audit_result.status,
            "status": audit_result.status,
            "rule_results": [],
            "preflight": audit_dict,
        }
        if audit_result.audit_path is not None:
            out["audit_path"] = audit_result.audit_path
        if audit_result.conflicts:
            out["conflicts"] = audit_result.conflicts
        if audit_result.cleanup_pending:
            out["cleanup_pending"] = True
        return out
    proposal = _strip_annotations(raw_record)
    verdict = _evaluate(root, proposal, human_override=False)
    rule_results = _rule_results_to_dicts(verdict)
    if verdict.final == "reject":
        return {
            "proposal_id": proposal_id,
            "current_verdict": "reject",
            "status": "rejected",
            "message": "blocked_by_hard_reject",
            "rule_results": rule_results,
            "preflight": {
                "status": "rejected",
                "verdict": "reject",
                "rule_results": rule_results,
                "message": "blocked_by_hard_reject",
            },
        }
    accept_pf = preflight(
        proposal,
        root,
        approval=approval,
        now=now,
        human_override=True,
    )
    preflight_dict = accept_pf.result.to_dict()
    if not accept_pf.ok:
        out = {
            "proposal_id": proposal_id,
            "current_verdict": accept_pf.result.verdict or "reject",
            "status": accept_pf.result.status,
            "rule_results": rule_results or accept_pf.rule_results,
            "preflight": preflight_dict,
        }
        if accept_pf.result.message is not None:
            out["message"] = accept_pf.result.message
        return out
    return {
        "proposal_id": proposal_id,
        "current_verdict": verdict.final,
        "status": "deferred" if verdict.final == "defer" else accept_pf.result.status,
        "rule_results": rule_results,
        "preflight": preflight_dict,
    }


def accept_inbox(
    vault: Path | str,
    proposal_id: str,
    approval: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> ApplyResult:
    proposal_id = safe_proposal_id(proposal_id)
    root = _require_vault(vault)
    with _vault_apply_lock(root):
        require_no_open_transaction(root)
        raw_record, inbox_path = _read_inbox_record(root, proposal_id)
        if _is_deferred_request(raw_record, inbox_path.stem):
            raise ValidateInputError(f"deferred_request cannot be applied: {proposal_id}")

        proposal = _strip_annotations(raw_record)
        result = _apply_locked(
            root,
            proposal,
            approval=approval,
            now=now,
            human_override=True,
            from_inbox=True,
        )
        if result.status in ("applied", "already_applied") or result.message == "blocked_by_hard_reject":
            # B7 minimal mitigation: re-fsync metadata parents before dropping inbox item.
            meta_dir = root / ".octopus-kb"
            rej_dir = meta_dir / "rejections"
            if rej_dir.is_dir() and not rej_dir.is_symlink():
                fsync_dir(rej_dir)
            if meta_dir.is_dir() and not meta_dir.is_symlink():
                fsync_dir(meta_dir)
            fsync_dir(root)
            _unlink_validated_inbox_item(root, inbox_path)
            fsync_dir(inbox_path.parent)
        else:
            updated = dict(raw_record)
            updated["last_attempt"] = {
                "at": _now_utc(),
                "status": result.status,
                "message": result.message,
            }
            _atomic_write_json(inbox_path, updated)
            fsync_dir(inbox_path.parent)
        return result


def reject_inbox(vault: Path | str, proposal_id: str, reason: str) -> dict[str, Any]:
    proposal_id = safe_proposal_id(proposal_id)
    root = _require_vault(vault)
    with _vault_apply_lock(root):
        require_no_open_transaction(root)
        raw_record, inbox_path = _read_inbox_record(root, proposal_id)
        proposal = _strip_annotations(raw_record)
        _write_rejection(root, proposal, source="human_rejected", reason=reason)
        _unlink_validated_inbox_item(root, inbox_path)
        fsync_dir(inbox_path.parent)
    return {"status": "rejected", "proposal_id": proposal_id, "reason": reason}


def _evaluate(root: Path, proposal: dict[str, Any], *, human_override: bool):
    rules = _load_vault_rules(root)
    try:
        vault_state = _build_vault_state(root)
    except OSError as exc:
        raise ValidateRuntimeError(str(exc)) from exc
    return evaluate_chain(
        proposal,
        vault_state,
        rules,
        human_override=human_override,
    )


def _read_inbox_record(root: Path, proposal_id: str) -> tuple[dict[str, Any], Path]:
    inbox_dir = _inbox_dir(root, create=False)
    try:
        check_casefold_dir_collision(inbox_dir, proposal_id, suffix=".json")
    except OSError as exc:
        raise ValidateRuntimeError(str(exc)) from exc
    path = inbox_dir / f"{proposal_id}.json"
    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        raise ValidateInputError(f"Inbox proposal does not exist: {proposal_id}") from exc
    except OSError as exc:
        raise ValidateRuntimeError(str(exc)) from exc
    if stat.S_ISLNK(st.st_mode):
        raise ValidateInputError(f"control_dir_symlink:.octopus-kb/inbox/{path.name}")
    if not stat.S_ISREG(st.st_mode):
        raise ValidateInputError(f"Inbox proposal does not exist: {proposal_id}")
    try:
        raw = _read_json(path)
    except OSError as exc:
        raise ValidateRuntimeError(str(exc)) from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidateInputError(f"Invalid inbox proposal JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValidateInputError("inbox_id_mismatch")
    record_id = raw.get("id")
    if not isinstance(record_id, str) or not record_id:
        raise ValidateInputError("inbox_id_mismatch")
    if record_id.casefold() != path.stem.casefold():
        raise ValidateInputError("inbox_id_mismatch")
    if record_id != path.stem:
        raise ValidateInputError("proposal_id_casefold_collision")
    return raw, path


def _load_inbox_proposal(vault: Path | str, proposal_id: str) -> tuple[Path, dict[str, Any], Path]:
    proposal_id = safe_proposal_id(proposal_id)
    root = _require_vault(vault)
    raw_record, path = _read_inbox_record(root, proposal_id)
    # _write_decision and inbox retention store review/attempt metadata alongside
    # the original proposal. Strip only those known annotations so arbitrary extra
    # fields still fail the strict proposal schema.
    return root, _strip_annotations(raw_record), path


def _write_rejection(
    root: Path,
    proposal: dict[str, Any],
    *,
    source: str,
    reason: str,
    rule_results: list[dict[str, str]] | None = None,
) -> Path:
    rejection_dir = require_control_dir(root, "rejections", create=True, sync_parent=True)
    try:
        safe_id = safe_proposal_id(proposal.get("id"))
        check_casefold_dir_collision(rejection_dir, safe_id, suffix=".json")
        filename = f"{safe_id}.json"
    except ValidateInputError as exc:
        if exc.args and exc.args[0] == "proposal_id_casefold_collision":
            raise
        raw_bytes = json.dumps(proposal, sort_keys=True).encode("utf-8")
        digest = hashlib.sha256(raw_bytes).hexdigest()[:16]
        filename = f"invalid-{digest}.json"
    target = rejection_dir / filename
    entry: dict[str, Any] = {
        "proposal_id": proposal.get("id"),
        "source": source,
        "reason": reason,
        "rejected_at": _now_utc(),
        "proposal": proposal,
    }
    if rule_results:
        entry["rule_results"] = rule_results
    _atomic_write_json(target, entry)
    fsync_dir(rejection_dir)
    fsync_dir(rejection_dir.parent)
    fsync_dir(root)
    return target


def _unlink_validated_inbox_item(root: Path, inbox_path: Path) -> None:
    """Validate containment, no symlinks, and no hard links via lstat before unlinking an inbox item."""
    inbox_dir = require_control_dir(root, "inbox", create=False)
    vault_real = root.resolve()
    rel = f".octopus-kb/inbox/{inbox_path.name}"
    if inbox_path.parent.resolve() != inbox_dir.resolve() or "/" in inbox_path.name or "\\" in inbox_path.name:
        raise ValidateInputError(f"control_tree_unsafe:{rel}")
    try:
        st = os.lstat(inbox_path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise ValidateRuntimeError(str(exc)) from exc
    if stat.S_ISLNK(st.st_mode):
        raise ValidateInputError(f"control_tree_unsafe:{rel} (control_dir_symlink:{rel})")
    if not stat.S_ISREG(st.st_mode):
        raise ValidateInputError(f"control_tree_unsafe:{rel}")
    if st.st_nlink > 1:
        raise ValidateInputError(f"control_tree_unsafe:{rel}:hardlink")
    resolved = inbox_path.resolve(strict=True)
    if not resolved.is_relative_to(vault_real):
        raise ValidateInputError(f"control_tree_unsafe:{rel}")
    inbox_path.unlink(missing_ok=True)


def _inbox_dir(root: Path, *, create: bool = True) -> Path:
    return require_control_dir(root, "inbox", create=create)


def _require_vault(vault: Path | str) -> Path:
    root = resolve_vault(vault)
    if not root.exists() or not root.is_dir():
        raise ValidateInputError(f"Vault is not a directory: {root}")
    return root


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _atomic_write_json(target: Path, data: dict[str, Any]) -> None:
    payload = (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8")
    atomic_write_bytes(target, payload)


def _now_utc() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
