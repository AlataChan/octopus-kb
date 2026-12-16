"""Validate, staged-apply, and recover proposal changes."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import stat
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from importlib.resources import files
from pathlib import Path, PurePosixPath
from typing import Any

from octopus_kb_compound import audit
from octopus_kb_compound.adapters.base import PreparedWrite
from octopus_kb_compound.adapters.obsidian.store import (
    FrontmatterNotRoundTrippableError,
    ObsidianStore,
    read_utf8_raw,
    safe_add_alias_render,
)
from octopus_kb_compound.canonical import _canonical_pages_by_key
from octopus_kb_compound.ckr.operations import CanonicalOp, operations_from_proposal
from octopus_kb_compound.frontmatter import parse_document
from octopus_kb_compound.lineage import (
    assess_lineage,
    canonicalize_sources,
    is_parser_managed,
    record_apply,
)
from octopus_kb_compound.lint import lint_pages
from octopus_kb_compound.models import LintFinding, PageRecord
from octopus_kb_compound.proposals import (
    ValidateInputError,
    ValidateRuntimeError,
    safe_proposal_id,
)
from octopus_kb_compound.resolver import (
    VaultRootError,
    atomic_write_bytes,
    check_casefold_dir_collision,
    check_control_tree,
    contained_destination,
    contained_leaf,
    find_inconsistent_dir_case,
    fsync_dir,
    is_canonical_rel_path,
    require_control_dir,
    require_inside,
    resolve_vault,
)
from octopus_kb_compound.txn import (
    ApplyResult,
    _path_write_boundary_error,
    _read_audit_entry,
    _vault_apply_lock,
    audit_status_result,
    execute_apply_txn,
    recover_locked,
    require_no_open_transaction,
)
from octopus_kb_compound.validators.declarative import (
    Rule,
    RuleSchemaError,
    VaultState,
    Verdict,
    evaluate_chain,
    load_rules,
)


__all__ = [
    "ApplyResult",
    "PreflightResult",
    "SEVERE_LINT_CODES",
    "ValidateInputError",
    "ValidateRuntimeError",
    "apply_proposal",
    "fsync_dir",
    "preflight",
    "recover_proposal",
    "validate_proposal_file",
]


SEVERE_LINT_CODES = {
    "SCHEMA_MISSING_FIELD",
    "SCHEMA_INVALID_FIELD",
    "SCHEMA_INVALID_CONDITIONAL",
    "BROKEN_LINK",
    "DUPLICATE_CANONICAL_PAGE",
    "CANONICAL_ALIAS_COLLISION",
    "ALIAS_COLLISION",
}


def _write_decision_if_closed(
    root: Path,
    directory: str,
    proposal: dict[str, Any],
    rule_results: list[dict[str, str]],
    *,
    locked: bool,
    status: str,
    reason: str | None = None,
    raw_bytes: bytes | None = None,
) -> None:
    """Write a decision under the vault lock (so check_control_tree runs first) if no txn is open."""

    def _do() -> None:
        if audit.find_open_transaction(root) is None:
            _write_decision(
                root, directory, proposal, rule_results,
                status=status, reason=reason, raw_bytes=raw_bytes,
            )

    if locked:
        _do()
    else:
        with _vault_apply_lock(root):
            _do()


def _require_proposal_id_or_reject(
    root: Path,
    proposal: object,
    raw_bytes: bytes,
    *,
    locked: bool,
) -> tuple[dict[str, Any], str]:
    try:
        if not isinstance(proposal, dict):
            raise ValidateInputError("invalid_proposal_id")
        return proposal, safe_proposal_id(proposal.get("id"))
    except ValidateInputError:
        payload = proposal if isinstance(proposal, dict) else {"raw": None}
        _write_decision_if_closed(
            root, "rejections", payload, [],
            locked=locked, status="rejected", reason="invalid_proposal_id", raw_bytes=raw_bytes,
        )
        raise


@dataclass
class PreflightResult:
    """Outcome of the shared, read-only preflight used by both dry validate and apply."""

    ok: bool
    proposal: dict[str, Any]
    result: ApplyResult
    verdict: Verdict | None = None
    rule_results: list[dict[str, str]] = field(default_factory=list)
    effective_override: dict[str, list[str]] | None = None
    authority: dict[str, Any] = field(default_factory=lambda: {"kind": "unledgered"})
    store: ObsidianStore | None = None
    ops: list[CanonicalOp] = field(default_factory=list)
    prepared: PreparedWrite | None = None
    # Side-effect descriptors consumed only by mutating apply (preflight writes nothing):
    is_hard_reject: bool = False
    decision_dir: str | None = None
    decision_status: str | None = None
    decision_reason: str | None = None
    decision_rule_results: list[dict[str, str]] = field(default_factory=list)
    decision_authority: dict[str, Any] | None = None
    decision_outcome: str | None = None
    record_apply_outcome: str | None = None


def preflight(
    proposal: dict[str, Any],
    vault: Path | str,
    *,
    verdict: Verdict | None = None,
    override: dict[str, list[str]] | None = None,
    approval: dict[str, Any] | None = None,
    now: datetime | None = None,
    human_override: bool = False,
    open_transaction: dict[str, Any] | None = None,
) -> PreflightResult:
    """Pure, read-only preflight shared by dry ``validate`` and ``apply``.

    Checks, in order:
    1. Declarative rule chain (builtins + optional ``.octopus-kb/rules.yaml``),
       reusing Tier A's canonical-path, dir-case, create-exists, and boundary rules.
    2. Write boundary containment.
    3. Target existence for ``add_alias`` and ``append_log`` (unless created earlier
       in the same proposal) and ``add_alias`` frontmatter round-trippability.
    4. Lineage and approval assessment.
    5. Primary unledgered source existence and SHA-256 integrity.
    6. Operation ``source_span`` bounds/source existence and CKR operation construction.
    7. In-memory ``prepare_ops`` and severe overlay lint check.

    Performs zero filesystem writes.
    """
    root = resolve_vault(vault)
    proposal_id = safe_proposal_id(proposal.get("id"))
    working = copy.deepcopy(proposal)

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

    rules = _load_vault_rules(root)
    evaluated = evaluate_chain(
        working,
        _build_vault_state(root),
        rules,
        human_override=allow_override,
        allowed_override_ids=allowed_override_ids,
    )
    rule_results = _rule_results_to_dicts(evaluated)
    if evaluated.final == "reject":
        return PreflightResult(
            ok=False,
            proposal=working,
            verdict=evaluated,
            rule_results=rule_results,
            is_hard_reject=True,
            result=ApplyResult(
                status="rejected",
                verdict=evaluated.final,
                rule_results=rule_results,
                open_transaction=open_transaction,
            ),
        )
    if evaluated.final == "defer":
        return PreflightResult(
            ok=False,
            proposal=working,
            verdict=evaluated,
            rule_results=rule_results,
            decision_dir="inbox",
            decision_status="deferred",
            decision_rule_results=rule_results,
            result=ApplyResult(
                status="deferred",
                verdict=evaluated.final,
                rule_results=rule_results,
                open_transaction=open_transaction,
            ),
        )

    effective_override = (
        {"overridden_rules": evaluated.overridden_rules}
        if allow_override
        else None
    )

    boundary_error = _write_boundary_error(root, working)
    if boundary_error is not None:
        return PreflightResult(
            ok=False,
            proposal=working,
            verdict=evaluated,
            rule_results=rule_results,
            decision_dir="rejections",
            decision_status="rejected_write_boundary",
            decision_reason=boundary_error,
            result=ApplyResult(
                status="rejected_write_boundary",
                verdict=evaluated.final,
                message=boundary_error,
                open_transaction=open_transaction,
            ),
        )

    missing_target = _target_existence_error(root, working)
    if missing_target is not None:
        return PreflightResult(
            ok=False,
            proposal=working,
            verdict=evaluated,
            rule_results=rule_results,
            decision_dir="rejections",
            decision_status="rejected",
            decision_reason=missing_target,
            result=ApplyResult(
                status="rejected",
                verdict=evaluated.final,
                message=missing_target,
                open_transaction=open_transaction,
            ),
        )

    if not _add_alias_ops_round_trippable(root, working):
        return PreflightResult(
            ok=False,
            proposal=working,
            verdict=evaluated,
            rule_results=rule_results,
            decision_dir="inbox",
            decision_status="deferred",
            decision_reason="frontmatter_not_round_trippable",
            result=ApplyResult(
                status="deferred",
                verdict="defer",
                message="frontmatter_not_round_trippable",
                open_transaction=open_transaction,
            ),
        )

    lineage_dir = require_control_dir(root, "lineage", create=False)
    check_casefold_dir_collision(lineage_dir, proposal_id, suffix=".json")
    canonicalize_sources(root, working)
    decision = assess_lineage(root, working, approval=approval, now=now)
    if not decision.allowed:
        return PreflightResult(
            ok=False,
            proposal=working,
            verdict=evaluated,
            rule_results=rule_results,
            authority=decision.authority,
            decision_dir="rejections",
            decision_status="rejected",
            decision_reason=decision.reason,
            decision_authority=decision.authority,
            decision_outcome=decision.reason,
            record_apply_outcome=decision.reason,
            result=ApplyResult(
                status="rejected",
                message=decision.reason,
                open_transaction=open_transaction,
            ),
        )

    primary_source = working.get("source")
    primary_path = primary_source.get("path") if isinstance(primary_source, dict) else None
    primary_is_managed = (
        isinstance(primary_path, str)
        and bool(primary_path)
        and is_parser_managed(root, primary_path)
    )
    if not primary_is_managed:
        source_error = _unledgered_source_error(root, working)
        if source_error is not None:
            return PreflightResult(
                ok=False,
                proposal=working,
                verdict=evaluated,
                rule_results=rule_results,
                authority=decision.authority,
                decision_dir="rejections",
                decision_status="rejected",
                decision_reason=source_error,
                decision_authority=decision.authority,
                decision_outcome=source_error,
                record_apply_outcome=source_error,
                result=ApplyResult(
                    status="rejected",
                    verdict=evaluated.final,
                    message=source_error,
                    open_transaction=open_transaction,
                ),
            )

    span_error = _source_span_error(root, working)
    if span_error is not None:
        return PreflightResult(
            ok=False,
            proposal=working,
            verdict=evaluated,
            rule_results=rule_results,
            authority=decision.authority,
            decision_dir="rejections",
            decision_status="rejected",
            decision_reason=span_error,
            result=ApplyResult(
                status="rejected",
                verdict=evaluated.final,
                message=span_error,
                open_transaction=open_transaction,
            ),
        )

    try:
        ops = operations_from_proposal(working)
    except ValueError as exc:
        reason = f"invalid_operation:{exc}"
        return PreflightResult(
            ok=False,
            proposal=working,
            verdict=evaluated,
            rule_results=rule_results,
            authority=decision.authority,
            decision_dir="rejections",
            decision_status="rejected",
            decision_reason=reason,
            result=ApplyResult(
                status="rejected",
                verdict=evaluated.final,
                message=reason,
                open_transaction=open_transaction,
            ),
        )

    store = ObsidianStore(root)
    try:
        prepared = store.prepare_ops(ops)
    except FrontmatterNotRoundTrippableError:
        return PreflightResult(
            ok=False,
            proposal=working,
            verdict=evaluated,
            rule_results=rule_results,
            authority=decision.authority,
            decision_dir="inbox",
            decision_status="deferred",
            decision_reason="frontmatter_not_round_trippable",
            result=ApplyResult(
                status="deferred",
                verdict="defer",
                message="frontmatter_not_round_trippable",
                open_transaction=open_transaction,
            ),
        )
    except FileNotFoundError as exc:
        reason = f"target_missing:{exc}"
        return PreflightResult(
            ok=False,
            proposal=working,
            verdict=evaluated,
            rule_results=rule_results,
            authority=decision.authority,
            decision_dir="rejections",
            decision_status="rejected",
            decision_reason=reason,
            result=ApplyResult(
                status="rejected",
                verdict=evaluated.final,
                message=reason,
                open_transaction=open_transaction,
            ),
        )
    except FileExistsError as exc:
        reason = f"target_exists:{exc}"
        return PreflightResult(
            ok=False,
            proposal=working,
            verdict=evaluated,
            rule_results=rule_results,
            authority=decision.authority,
            decision_dir="rejections",
            decision_status="rejected",
            decision_reason=reason,
            result=ApplyResult(
                status="rejected",
                verdict=evaluated.final,
                message=reason,
                open_transaction=open_transaction,
            ),
        )
    except VaultRootError as exc:
        reason = str(exc)
        return PreflightResult(
            ok=False,
            proposal=working,
            verdict=evaluated,
            rule_results=rule_results,
            authority=decision.authority,
            decision_dir="rejections",
            decision_status="rejected_write_boundary",
            decision_reason=reason,
            result=ApplyResult(
                status="rejected_write_boundary",
                verdict=evaluated.final,
                message=reason,
                open_transaction=open_transaction,
            ),
        )
    except RuntimeError as exc:
        raise ValidateRuntimeError(str(exc)) from exc

    if _introduces_severe_lint(root, prepared.content_by_path):
        return PreflightResult(
            ok=False,
            proposal=working,
            verdict=evaluated,
            rule_results=rule_results,
            authority=decision.authority,
            decision_dir="rejections",
            decision_status="rejected_post_lint",
            decision_reason="post-apply lint failed",
            result=ApplyResult(
                status="rejected_post_lint",
                verdict=evaluated.final,
                open_transaction=open_transaction,
            ),
        )

    return PreflightResult(
        ok=True,
        proposal=working,
        verdict=evaluated,
        rule_results=rule_results,
        effective_override=effective_override,
        authority=decision.authority,
        store=store,
        ops=ops,
        prepared=prepared,
        result=ApplyResult(
            status=evaluated.final,
            verdict=evaluated.final,
            rule_results=rule_results,
            open_transaction=open_transaction,
        ),
    )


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
        raw_proposal = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidateInputError(f"Invalid proposal JSON: {exc}") from exc

    if apply:
        with _vault_apply_lock(root):
            proposal, _ = _require_proposal_id_or_reject(root, raw_proposal, raw_bytes, locked=True)
            return _apply_locked(
                root, proposal, override=override, approval=approval, now=now, from_validate=True
            )

    # D7: dry validate is strictly read-only (no inbox/, rejections/, audit/, or lock writes).
    check_control_tree(root)
    if not isinstance(raw_proposal, dict):
        raise ValidateInputError("invalid_proposal_id")
    proposal_id = safe_proposal_id(raw_proposal.get("id"))
    try:
        open_txn = audit.find_open_transaction(root)
        existing_audit = audit.find_entry(root, proposal_id)
    except (ValidateInputError, ValidateRuntimeError):
        raise
    except OSError as exc:
        raise ValidateRuntimeError(str(exc)) from exc
    if existing_audit is not None:
        entry = _read_audit_entry(existing_audit)
        if entry.get("status") != "rolled_back" or entry.get("cleanup_pending"):
            return audit_status_result(root, existing_audit, entry, open_transaction=open_txn)

    return preflight(
        raw_proposal,
        root,
        override=override,
        approval=approval,
        now=now,
        open_transaction=open_txn,
    ).result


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
    root = resolve_vault(vault)
    if not root.exists() or not root.is_dir():
        raise ValidateInputError(f"Vault is not a directory: {root}")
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
    from_inbox: bool = False,
) -> ApplyResult:
    proposal_id = safe_proposal_id(proposal.get("id"))

    require_no_open_transaction(root)

    try:
        existing_audit = audit.find_entry(root, proposal_id)
    except (ValidateInputError, ValidateRuntimeError):
        raise
    except OSError as exc:
        raise ValidateRuntimeError(str(exc)) from exc
    attempt_num = 1
    if existing_audit is not None:
        entry = _read_audit_entry(existing_audit)
        if entry.get("status") == "rolled_back":
            attempt_num = audit.entry_attempt(existing_audit) + 1
        else:
            return audit_status_result(root, existing_audit, entry)

    pf = preflight(
        proposal,
        root,
        verdict=verdict,
        override=override,
        approval=approval,
        now=now,
        human_override=human_override,
    )
    if not pf.ok:
        if pf.is_hard_reject and pf.verdict is not None:
            return _handle_hard_reject(
                root,
                pf.proposal,
                pf.verdict,
                pf.rule_results,
                from_validate=from_validate,
                from_inbox=from_inbox,
            )
        if pf.record_apply_outcome is not None:
            record_apply(root, proposal_id, pf.authority, pf.record_apply_outcome, attempt=attempt_num)
        if pf.decision_dir is not None and pf.decision_status is not None:
            _write_decision(
                root,
                pf.decision_dir,
                pf.proposal,
                pf.decision_rule_results,
                status=pf.decision_status,
                reason=pf.decision_reason,
                authority=pf.decision_authority,
                outcome=pf.decision_outcome,
            )
        return pf.result

    store = pf.store or ObsidianStore(root)
    return execute_apply_txn(
        root,
        pf.proposal,
        proposal_id,
        store,
        pf.ops,
        verdict_final=pf.verdict.final if pf.verdict else None,
        effective_override=pf.effective_override,
        authority=pf.authority,
        attempt_num=attempt_num,
        introduces_severe_lint=_introduces_severe_lint,
        write_decision=_write_decision,
        prepared=pf.prepared,
    )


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
        return recover_locked(
            root,
            proposal_id,
            force_legacy=force_legacy,
        )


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


def _write_boundary_error(vault: Path, proposal: dict[str, Any]) -> str | None:
    targets: list[str] = []
    for op in proposal.get("operations", []):
        target = _op_target(op)
        if not target:
            continue
        err = _path_write_boundary_error(vault, target)
        if err is not None:
            return err
        if not is_canonical_rel_path(target):
            return f"noncanonical_path:{target}"
        targets.append(target)
    dir_conflict = find_inconsistent_dir_case(targets, vault)
    if dir_conflict is not None:
        return f"inconsistent_dir_case:{dir_conflict[0]}|{dir_conflict[1]}"
    return None


def _op_target(op: dict[str, Any]) -> str | None:
    target = op.get("path") or op.get("target_page")
    return target if isinstance(target, str) else None


def _handle_hard_reject(
    root: Path,
    proposal: dict[str, Any],
    evaluated: Verdict,
    rule_results: list[dict[str, str]],
    *,
    from_validate: bool,
    from_inbox: bool,
) -> ApplyResult:
    """Single terminal handler for every hard rule rejection under the vault lock."""
    if from_inbox:
        _write_decision(
            root,
            "rejections",
            proposal,
            rule_results,
            status="rejected",
            reason="blocked_by_hard_reject",
        )
        return ApplyResult(
            status="rejected",
            verdict=evaluated.final,
            rule_results=rule_results,
            message="blocked_by_hard_reject",
        )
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
    decision_dir = require_control_dir(vault, directory, create=True, sync_parent=True)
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
        payload["reason"] = reason if reason is not None else rule_results[0]["reason"]
    elif reason is not None:
        payload["reason"] = reason
    if authority is not None:
        payload["authority"] = authority
    if outcome is not None:
        payload["outcome"] = outcome
    raw_payload = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    atomic_write_bytes(target, raw_payload)
    fsync_dir(decision_dir)
    return target


def _rule_results_to_dicts(verdict: Verdict) -> list[dict[str, str]]:
    return [
        {"rule_id": result.rule_id, "verdict": result.verdict, "reason": result.reason}
        for result in verdict.rule_results
    ]


def _target_existence_error(root: Path, proposal: dict[str, Any]) -> str | None:
    created_keys: set[str] = set()
    for op in proposal.get("operations") or []:
        if not isinstance(op, dict):
            continue
        kind = op.get("op")
        if kind == "create_page":
            path = op.get("path")
            if isinstance(path, str) and path:
                created_keys.add(_normalize_target_key(path))
            continue
        if kind in ("add_alias", "append_log"):
            target = _op_target(op)
            if not target:
                continue
            if _normalize_target_key(target) in created_keys:
                continue
            try:
                dest = contained_destination(root, target)
            except VaultRootError:
                return f"target_missing:{target}"
            if not dest.is_file():
                return f"target_missing:{target}"
    return None


def _source_span_error(root: Path, proposal: dict[str, Any]) -> str | None:
    for op in proposal.get("operations") or []:
        if not isinstance(op, dict):
            continue
        span = op.get("source_span")
        if span is None:
            continue
        if not isinstance(span, dict):
            return "invalid_source_span"
        span_path = span.get("path")
        start_line = span.get("start_line")
        end_line = span.get("end_line")
        if (
            not isinstance(span_path, str)
            or not span_path
            or isinstance(start_line, bool)
            or isinstance(end_line, bool)
            or not isinstance(start_line, int)
            or not isinstance(end_line, int)
            or start_line < 1
            or end_line < start_line
        ):
            return f"invalid_source_span:{span_path}:{start_line}-{end_line}"
        try:
            candidate = require_inside(root, span_path)
            real_target = contained_leaf(root, candidate)
        except VaultRootError:
            return f"span_source_missing:{span_path}"
        if not real_target.is_file():
            return f"span_source_missing:{span_path}"
        try:
            text = real_target.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return f"span_source_missing:{span_path}"
        line_count = len(text.splitlines())
        if end_line > line_count:
            return f"span_out_of_bounds:{span_path}:{start_line}-{end_line}/{line_count}"
    return None


def _normalize_target_key(path: str) -> str:
    return unicodedata.normalize("NFC", PurePosixPath(path).as_posix()).casefold()


def _load_vault_rules(root: Path) -> list[Rule]:
    meta_dir = require_control_dir(root, create=False)
    user_rules: Path | None = None
    candidate = meta_dir / "rules.yaml"
    try:
        st = os.lstat(candidate)
    except FileNotFoundError:
        st = None
    if st is not None:
        if stat.S_ISLNK(st.st_mode):
            raise ValidateInputError(
                "control_tree_unsafe:.octopus-kb/rules.yaml "
                "(control_dir_symlink:.octopus-kb/rules.yaml)"
            )
        if not stat.S_ISREG(st.st_mode):
            raise ValidateInputError("control_tree_unsafe:.octopus-kb/rules.yaml")
        user_rules = candidate
    try:
        return load_rules(_builtins_rules_path(), user_rules)
    except RuleSchemaError as exc:
        raise ValidateInputError(str(exc)) from exc


def _builtins_rules_path():
    return files("octopus_kb_compound").joinpath("validators", "builtins.yaml")
