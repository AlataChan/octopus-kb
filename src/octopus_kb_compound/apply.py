"""Validate, staged-apply, and recover proposal changes."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

from octopus_kb_compound import audit
from octopus_kb_compound.adapters.obsidian.store import ObsidianStore
from octopus_kb_compound.canonical import _canonical_pages_by_key
from octopus_kb_compound.ckr.operations import operations_from_proposal
from octopus_kb_compound.frontmatter import parse_document
from octopus_kb_compound.lint import lint_pages
from octopus_kb_compound.models import LintFinding, PageRecord
from octopus_kb_compound.lineage import assess_lineage, canonicalize_sources, record_apply
from octopus_kb_compound.proposals import (
    ValidateInputError,
    ValidateRuntimeError,
    load_proposal,
    safe_proposal_id,
)
from octopus_kb_compound.resolver import require_inside, resolve_vault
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

    existing_audit = audit.find_entry(root, proposal_id)
    if existing_audit is not None:
        entry = _read_json(existing_audit)
        status = entry.get("status")
        if status == "applied":
            return ApplyResult(status="already_applied", audit_path=_rel(existing_audit, root))
        if status == "pending":
            raise ValidateInputError(f"pending audit exists; run kb recover {proposal_id} first")
        if status == "rolled_back":
            raise ValidateInputError(f"proposal {proposal_id} was previously rolled back")

    rules = load_rules(_builtins_rules_path())
    verdict = evaluate_chain(proposal, _build_vault_state(root), rules)
    rule_results = _rule_results_to_dicts(verdict)
    if verdict.final == "reject":
        _write_decision(root, "rejections", proposal, rule_results, status="rejected")
        return ApplyResult(status="rejected", verdict=verdict.final, rule_results=rule_results)
    if verdict.final == "defer":
        _write_decision(root, "inbox", proposal, rule_results, status="deferred")
        return ApplyResult(status="deferred", verdict=verdict.final, rule_results=rule_results)
    if not apply:
        return ApplyResult(status=verdict.final, verdict=verdict.final, rule_results=rule_results)

    return apply_proposal(root, proposal, verdict=verdict, override=override, approval=approval, now=now)


def apply_proposal(
    vault: Path | str,
    proposal: dict[str, Any],
    *,
    verdict: Verdict | None = None,
    override: dict[str, list[str]] | None = None,
    approval: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> ApplyResult:
    root = Path(vault)
    proposal_id = safe_proposal_id(proposal.get("id"))
    canonicalize_sources(root, proposal)
    decision = assess_lineage(root, proposal, approval=approval, now=now)
    if not decision.allowed:
        record_apply(root, proposal_id, decision.authority, decision.reason)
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
    boundary_error = _write_boundary_error(root, proposal)
    if boundary_error is not None:
        _write_decision(root, "rejections", proposal, [], status="rejected_write_boundary", reason=boundary_error)
        return ApplyResult(status="rejected_write_boundary", verdict=verdict.final if verdict else None, message=boundary_error)

    store = ObsidianStore(root)
    ops = operations_from_proposal(proposal)
    txn_root = root / ".octopus-kb" / "txn"
    txn_dir = txn_root / proposal_id
    if txn_dir.is_symlink():
        raise ValidateInputError("invalid_staging_path")
    if txn_dir.exists():
        shutil.rmtree(txn_dir)
    backup_dir = txn_dir / "backup"
    new_dir = txn_dir / "new"
    backup_dir.mkdir(parents=True, exist_ok=True)
    new_dir.mkdir(parents=True, exist_ok=True)

    try:
        prepared = store.prepare_ops(ops)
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
                backup_target.parent.mkdir(parents=True, exist_ok=True)
                backup_target.write_bytes(before_bytes)
            else:
                before_sha = None
            file_hashes[rel_path] = {
                "before_sha256": before_sha,
                "after_sha256": after_sha,
            }
            staged_target = new_dir / rel_path
            staged_target.parent.mkdir(parents=True, exist_ok=True)
            staged_target.write_bytes(staged_bytes)

        if _introduces_severe_lint(root, prepared.content_by_path):
            shutil.rmtree(txn_dir, ignore_errors=True)
            _write_decision(root, "rejections", proposal, [], status="rejected_post_lint", reason="post-apply lint failed")
            return ApplyResult(status="rejected_post_lint", verdict=verdict.final if verdict else None)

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
            override=override,
            authority=decision.authority,
        )

        store.apply_ops(ops, prepared=prepared, staged_dir=new_dir)

        audit.mark_applied(audit_path, audit.vault_markdown_sha(root))
        record_apply(root, proposal_id, decision.authority, "applied")
        shutil.rmtree(txn_dir, ignore_errors=True)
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

    raw_hashes = entry.get("file_hashes")
    has_hashes = _has_valid_file_hashes(raw_hashes, modified, created)
    if not has_hashes:
        if not force_legacy:
            return ApplyResult(
                status="recovery_refused",
                audit_path=_rel(audit_path, root),
                message="recovery_refused:legacy_ledger_requires_force_legacy",
            )
    else:
        assert isinstance(raw_hashes, dict)
        refusal = _check_recovery_hashes(root, backup, modified, created, raw_hashes)
        if refusal is not None:
            return ApplyResult(
                status="recovery_refused",
                audit_path=_rel(audit_path, root),
                message=refusal,
            )

    for rel_path in modified:
        source = backup / rel_path
        destination = root / rel_path
        if source.exists():
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
    for rel_path in created:
        (root / rel_path).unlink(missing_ok=True)

    if is_legacy_dir:
        for child_name in ("backup", "new"):
            child = txn_dir / child_name
            if child.exists() and not child.is_symlink():
                shutil.rmtree(child, ignore_errors=True)
    else:
        if txn_dir.exists() and not txn_dir.is_symlink():
            shutil.rmtree(txn_dir, ignore_errors=True)

    audit.mark_rolled_back(audit_path)
    return ApplyResult(status="rolled_back", audit_path=_rel(audit_path, root))


def _build_vault_state(vault: Path) -> VaultState:
    pages = ObsidianStore(vault).list_page_records()
    canonical_keys = set(_canonical_pages_by_key(pages))
    page_titles = {page.title for page in pages}
    return VaultState(canonical_keys=canonical_keys, page_titles=page_titles)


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


def _path_write_boundary_error(vault: Path, target: str) -> str | None:
    if not isinstance(target, str) or not target or "\\" in target:
        return f"operation target is invalid: {target!r}"
    pure = PurePosixPath(target)
    if pure.is_absolute():
        return f"operation target is absolute: {target}"
    if ".." in pure.parts or "." in pure.parts:
        return f"operation target escapes vault: {target}"
    if any(part.startswith(".") for part in pure.parts):
        return f"operation target uses hidden path: {target}"
    root = vault.resolve()
    resolved = (vault / target).resolve()
    if not resolved.is_relative_to(root) or resolved == root:
        return f"operation target is outside vault: {target}"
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
        base = root / ".octopus-kb" / "staging"
    elif raw_staging == expected_txn:
        is_legacy = False
        base = root / ".octopus-kb" / "txn"
    else:
        raise ValidateInputError(f"invalid_staging_path: {raw_staging!r}")

    txn_dir = base / proposal_id
    if txn_dir.is_symlink():
        raise ValidateInputError("invalid_staging_path")
    base_resolved = base.resolve()
    txn_resolved = txn_dir.resolve()
    if not txn_resolved.is_relative_to(base_resolved) or txn_resolved == base_resolved:
        raise ValidateInputError("invalid_staging_path")
    return txn_dir, is_legacy


def _has_symlink_component(base: Path, rel_parts: tuple[str, ...]) -> bool:
    cur = base
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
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


def _check_recovery_hashes(
    root: Path,
    backup: Path,
    modified: list[str],
    created: list[str],
    file_hashes: dict[str, dict[str, str | None]],
) -> str | None:
    for rel_path in modified:
        dest = root / rel_path
        if dest.is_symlink() or not dest.is_file():
            return f"recovery_refused:{rel_path}:changed_since_txn"
        current_sha = _sha256_file(dest)
        before_sha = file_hashes[rel_path]["before_sha256"]
        after_sha = file_hashes[rel_path]["after_sha256"]
        if current_sha not in (before_sha, after_sha):
            return f"recovery_refused:{rel_path}:changed_since_txn"
        if current_sha != before_sha:
            source = backup / rel_path
            if source.is_symlink() or not source.is_file() or _sha256_file(source) != before_sha:
                return f"recovery_refused:{rel_path}:backup_missing_or_corrupt"
    for rel_path in created:
        dest = root / rel_path
        if dest.exists() or dest.is_symlink():
            if dest.is_symlink() or not dest.is_file():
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
    decision_dir = vault / ".octopus-kb" / directory
    decision_dir.mkdir(parents=True, exist_ok=True)
    try:
        proposal_id = safe_proposal_id(proposal.get("id"))
        filename = f"{proposal_id}.json"
    except ValidateInputError:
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
    target.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return target


def _rule_results_to_dicts(verdict: Verdict) -> list[dict[str, str]]:
    return [
        {"rule_id": result.rule_id, "verdict": result.verdict, "reason": result.reason}
        for result in verdict.rule_results
    ]


def _builtins_rules_path() -> Path:
    return Path(__file__).resolve().parent / "validators" / "builtins.yaml"


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _rel(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()
