"""Human exception inbox for deferred proposals."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from octopus_kb_compound.apply import (
    ApplyResult,
    ValidateInputError,
    _apply_locked,
    _build_vault_state,
    _builtins_rules_path,
    _rule_results_to_dicts,
    _vault_apply_lock,
)
from octopus_kb_compound.proposals import safe_proposal_id
from octopus_kb_compound.resolver import resolve_vault
from octopus_kb_compound.validators.declarative import evaluate_chain, load_rules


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
    deferred = []
    for path in sorted(_inbox_dir(root).glob("*.json")):
        proposal = _read_json(path)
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
    return {"deferred": deferred, "count": len(deferred)}


def review_inbox(vault: Path | str, proposal_id: str) -> dict[str, Any]:
    proposal_id = safe_proposal_id(proposal_id)
    root = _require_vault(vault)
    raw_record, inbox_path = _read_inbox_record(root, proposal_id)
    if _is_deferred_request(raw_record, inbox_path.stem):
        return {
            "proposal_id": proposal_id,
            "kind": "deferred_request",
            "current_verdict": "defer",
            "reason": raw_record.get("reason"),
            "rule_results": [],
        }
    proposal = _strip_annotations(raw_record)
    verdict = _evaluate(root, proposal, human_override=False)
    return {
        "proposal_id": proposal_id,
        "current_verdict": verdict.final,
        "rule_results": _rule_results_to_dicts(verdict),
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
        raw_record, inbox_path = _read_inbox_record(root, proposal_id)
        if _is_deferred_request(raw_record, inbox_path.stem):
            raise ValidateInputError(f"deferred_request cannot be applied: {proposal_id}")
        proposal = _strip_annotations(raw_record)
        verdict = _evaluate(root, proposal, human_override=True)
        if verdict.final != "pass":
            _write_rejection(
                root,
                proposal,
                source="blocked_by_hard_reject",
                reason="blocked_by_hard_reject",
                rule_results=_rule_results_to_dicts(verdict),
            )
            inbox_path.unlink(missing_ok=True)
            return ApplyResult(
                status="rejected",
                verdict=verdict.final,
                rule_results=_rule_results_to_dicts(verdict),
                message="blocked_by_hard_reject",
            )

        result = _apply_locked(
            root,
            proposal,
            verdict=verdict,
            override={"overridden_rules": verdict.overridden_rules},
            approval=approval,
            now=now,
        )
        if result.status in ("applied", "already_applied"):
            inbox_path.unlink(missing_ok=True)
        else:
            updated = dict(raw_record)
            updated["last_attempt"] = {
                "at": _now_utc(),
                "status": result.status,
                "message": result.message,
            }
            _atomic_write_json(inbox_path, updated)
        return result


def reject_inbox(vault: Path | str, proposal_id: str, reason: str) -> dict[str, Any]:
    proposal_id = safe_proposal_id(proposal_id)
    root, proposal, inbox_path = _load_inbox_proposal(vault, proposal_id)
    _write_rejection(root, proposal, source="human_rejected", reason=reason)
    inbox_path.unlink(missing_ok=True)
    return {"status": "rejected", "proposal_id": proposal_id, "reason": reason}


def _evaluate(root: Path, proposal: dict[str, Any], *, human_override: bool):
    rules = load_rules(_builtins_rules_path())
    return evaluate_chain(
        proposal,
        _build_vault_state(root),
        rules,
        human_override=human_override,
    )


def _read_inbox_record(root: Path, proposal_id: str) -> tuple[dict[str, Any], Path]:
    path = _inbox_dir(root) / f"{proposal_id}.json"
    if not path.exists() or not path.is_file():
        raise ValidateInputError(f"Inbox proposal does not exist: {proposal_id}")
    return _read_json(path), path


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
    rejection_dir = root / ".octopus-kb" / "rejections"
    rejection_dir.mkdir(parents=True, exist_ok=True)
    try:
        safe_id = safe_proposal_id(proposal.get("id"))
        filename = f"{safe_id}.json"
    except ValidateInputError:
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
    return target


def _inbox_dir(root: Path) -> Path:
    path = root / ".octopus-kb" / "inbox"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _require_vault(vault: Path | str) -> Path:
    root = resolve_vault(vault)
    if not root.exists() or not root.is_dir():
        raise ValidateInputError(f"Vault is not a directory: {root}")
    return root


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _atomic_write_json(target: Path, data: dict[str, Any]) -> None:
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


def _now_utc() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
