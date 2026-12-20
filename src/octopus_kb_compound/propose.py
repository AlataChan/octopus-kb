"""LLM-backed proposal generation for raw source ingestion."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import stat
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from importlib.resources import files
from pathlib import Path
from typing import Any

from octopus_kb_compound import txn
from octopus_kb_compound.catalog import build_wiki_catalog
from octopus_kb_compound.config import (
    DEFAULT_JSON_MODE,
    DEFAULT_MAX_OUTPUT_TOKENS,
    DEFAULT_SEND_TEMPERATURE,
    ConfigError,
    load_config,
)
from octopus_kb_compound.profile import ProfileError
from octopus_kb_compound.controls import (
    INVALID_SERVED_MODEL,
    ActiveSecretLeakError,
    InterpretationStore,
    PolicyError,
    Reservation,
    accounted_input,
    assert_no_active_secret,
    interpretation_key,
    is_valid_served_model,
    load_budget,
    load_policy,
    request_digest,
    safe_diag,
    sanitize_endpoint,
    sanitize_served_model,
    secret_scope,
)
from octopus_kb_compound.active import load_view
from octopus_kb_compound.proposals import (
    ProposalCollisionError,
    ValidateInputError,
)
from octopus_kb_compound.resolver import (
    VaultRootError,
    atomic_write_bytes,
    check_control_tree,
    deployment_tenant,
    fsync_dir,
    is_managed_path,
    is_revision_tree,
    require_control_dir,
    require_inside,
    resolve_vault,
    vault_relative,
)
from octopus_kb_compound.lineage import (
    PartBindingError,
    managed_source,
    trusted_part_binding,
    write_lineage,
)
from octopus_kb_compound import llm as llm_mod
from octopus_kb_compound.llm import (
    ChatClient,
    ChatRequest,
    LLMCredentialLeakError,
    LLMError,
    LLMInvalidOutputError,
    LLMNetworkError,
    LLMOutputTruncatedError,
    LLMRateLimitError,
)
from octopus_kb_compound.proposals import (
    proposal_id_from_key,
    save_proposal,
    validate_proposal_dict,
    validate_proposal_error_paths,
    validate_propose_response_error_paths,
)


class ProposeInputError(ValueError):
    """Invalid user input for `octopus-kb propose`."""


class ProposeRuntimeError(RuntimeError):
    """Runtime failure while producing a proposal."""


class ProposeDeferred(ProposeRuntimeError):
    """The prompt was not sent. The part is in the inbox."""

    def __init__(self, reason: str, measured_size: int, path: str, message: str | None = None):
        self.reason = reason
        self.measured_size = measured_size
        self.path = path
        super().__init__(message or reason)


@dataclass(frozen=True)
class _Send:
    content: str
    key: str
    replayed: bool
    base_digest: str
    attempt_digest: str
    served_model: str
    body_length: int | None = None
    body_sha256: str | None = None


@dataclass(frozen=True)
class ProposeResult:
    proposal_id: str
    path: str
    operations: int
    replayed: bool = False

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "proposal_id": self.proposal_id,
            "path": self.path,
            "operations": self.operations,
        }
        if self.replayed:
            payload["replayed"] = True
        return payload


def propose_from_raw(
    raw_file: Path,
    vault: Path,
    *,
    profile_name: str | None = None,
    provenance: str | None = None,
    _require_lineage: bool = False,
) -> ProposeResult:
    root = resolve_vault(vault)
    source = require_inside(root, raw_file)
    _validate_inputs(source, root)
    try:
        check_control_tree(root)
    except ValidateInputError as exc:
        raise ProposeInputError(str(exc)) from exc

    canonical = managed_source(root, source)
    relative = canonical if canonical is not None else vault_relative(root, source)
    if is_revision_tree(relative):
        view = load_view(root)
        pinned = view.text_by_path.get(relative)
        if pinned is None:
            raise VaultRootError("inactive_revision")
        raw_bytes = pinned.encode("utf-8")
    else:
        if is_managed_path(root.resolve()):
            raise VaultRootError("managed_root")
        raw_bytes = source.read_bytes()
    raw_body = raw_bytes.decode("utf-8", errors="replace")
    raw_sha = hashlib.sha256(raw_bytes).hexdigest()
    raw_rel_path = relative if canonical is not None else _relative_path(source, root)

    try:
        config = load_config(root)
        profile_key = profile_name or config.default_profile
        profile = config.resolve_profile(profile_name)
    except ConfigError as exc:
        raise ProposeInputError(str(exc)) from None

    prompt_path = _prompt_path()
    prompt_bytes = prompt_path.read_bytes()
    prompt_sha = hashlib.sha256(prompt_bytes).hexdigest()
    prompt_template = prompt_bytes.decode("utf-8")

    source_provenance = provenance or raw_rel_path
    lineage_required = _require_lineage or _source_requires_lineage(root, canonical)
    max_catalog_bytes = config.propose.max_catalog_bytes
    with secret_scope((profile.api_key, *llm_mod._proxy_passwords(profile.base_url))):
        _assert_local_fields_credential_free(
            source_path=raw_rel_path,
            provenance=source_provenance,
            profile_name=profile_key,
            model=profile.model,
        )
        try:
            budget = load_budget()
            policy = load_policy()
        except (PolicyError, ValueError) as exc:
            raise ProposeInputError(str(exc)) from None

        catalog_text = ""
        if max_catalog_bytes > 0:
            try:
                catalog_result = build_wiki_catalog(
                    root,
                    raw_body=raw_body,
                    policy=policy,
                    endpoint=profile.base_url,
                    model=profile.model,
                    max_catalog_bytes=max_catalog_bytes,
                )
            except ProfileError as exc:
                raise ProposeInputError(str(exc)) from None
            if not catalog_result.allowed:
                denial_msg = _policy_denial_message(
                    catalog_result.disposition,
                    profile_name=profile_key,
                    endpoint=profile.base_url,
                    model=profile.model,
                )
                _defer(
                    root,
                    catalog_result.disposition,
                    0,
                    source_provenance,
                    diagnostic=denial_msg,
                    message=denial_msg,
                )
            catalog_text = catalog_result.text
            if catalog_result.stderr_warning:
                print(catalog_result.stderr_warning, file=sys.stderr)

        prompt, prompt_segments = _render_prompt_segments(
            prompt_template,
            {
                "raw_path": raw_rel_path,
                "raw_body": raw_body,
                "existing_catalog": catalog_text,
                "page_rules": _render_page_rules(),
                "response_schema": _response_schema_path().read_text(encoding="utf-8"),
            },
        )

        client = ChatClient(**profile.as_client_kwargs())
        try:
            (
                parsed_reply,
                raw_response,
                response_key,
                replayed,
                producing_attempt,
                base_digest,
                attempt_digest,
                served_model,
            ) = _request_proposal_json(
                client,
                prompt,
                root,
                provenance=source_provenance,
                prompt_digest=prompt_sha,
                endpoint=profile.base_url,
                model=profile.model,
                profile_name=profile_key,
                source_sha256=raw_sha,
                raw_body=raw_body,
                raw_rel_path=raw_rel_path,
                catalog_text=catalog_text,
                max_catalog_bytes=max_catalog_bytes,
                prompt_segments=prompt_segments,
                budget=budget,
                policy=policy,
                send_temperature=profile.send_temperature,
                json_mode=profile.json_mode,
                max_output_tokens=profile.max_output_tokens,
            )
        except LLMError as exc:
            raise ProposeRuntimeError(str(exc)) from None

        proposal_id = proposal_id_from_key(response_key)
        stamp_kwargs = {
            "proposal_id": proposal_id,
            "raw_rel_path": raw_rel_path,
            "raw_sha": raw_sha,
            "profile_key": profile_key,
            "model": profile.model,
            "prompt_sha": prompt_sha,
        }

        with txn._vault_apply_lock(root):
            # Step 6.1: stamp and validate this call's candidate before touching store or disk.
            candidate, candidate_raw_ops, normalized_reply = _validate_selected_proposal(
                root, raw_response, parsed=parsed_reply, **stamp_kwargs
            )
            existing_saved, existing_present = _load_existing_proposal(root, proposal_id)

            # Step 6.2: re-read accepted winner for this key inside the vault lock.
            store = InterpretationStore(root)
            winner = store.read_winner(response_key)
            if winner is not None:
                winner_text = str(winner.get("response_text") or "")
                if winner_text == raw_response:
                    selected = candidate
                    selected_raw_ops: Any = candidate_raw_ops
                else:
                    selected, selected_raw_ops, _ = _validate_selected_proposal(
                        root, winner_text, parsed=_UNPARSED, **stamp_kwargs
                    )
                from_store = True
            else:
                # Step 6.3: no winner — compare candidate with any saved proposal before publish.
                if existing_present:
                    if existing_saved is None or not _proposal_matches(
                        existing_saved, candidate, legacy_ops=None
                    ):
                        raise ProposalCollisionError(f"proposal id already exists: {proposal_id}")
                stored = store.publish(
                    response_key,
                    normalized_reply,
                    provenance=source_provenance,
                    request_digest_hex=base_digest,
                    attempt=producing_attempt,
                    served_model=served_model,
                )
                if stored == normalized_reply:
                    selected = candidate
                    selected_raw_ops = None
                    from_store = False
                else:
                    selected, selected_raw_ops, _ = _validate_selected_proposal(
                        root, stored, parsed=_UNPARSED, **stamp_kwargs
                    )
                    from_store = True
            if not replayed:
                store.record_attempt(
                    response_key,
                    provenance=source_provenance,
                    request_digest_hex=attempt_digest,
                    attempt=producing_attempt,
                    served_model=served_model,
                    reason="accepted",
                )

            # Step 6.4: compare selected reply with saved proposal; reuse or save fresh UTC time.
            if existing_present:
                if existing_saved is not None and _proposal_matches(
                    existing_saved,
                    selected,
                    legacy_ops=selected_raw_ops if from_store else None,
                ):
                    final_proposal = existing_saved
                    saved = root / ".octopus-kb" / "proposals" / f"{proposal_id}.json"
                else:
                    raise ProposalCollisionError(f"proposal id already exists: {proposal_id}")
            else:
                selected["created_at"] = _now_utc_iso()
                error_paths = validate_proposal_error_paths(selected, check_formats=True)
                if error_paths:
                    _reject_schema_invalid(root, normalized_reply.encode("utf-8"), error_paths)
                    raise ProposeRuntimeError("proposal schema invalid")
                saved = save_proposal(selected, root)
                final_proposal = selected

            # Step 6.5: write lineage from the saved proposal on every path, including reuse.
            lineage_path = write_lineage(root, final_proposal)
            if lineage_required and lineage_path is None:
                raise ProposeRuntimeError(
                    "lineage_write_failed: managed source could not be resolved"
                )

            return ProposeResult(
                proposal_id=str(final_proposal["id"]),
                path=saved.relative_to(root).as_posix(),
                operations=len(final_proposal.get("operations", [])),
                replayed=replayed,
            )


_UNPARSED = object()
_IGNORED_BOOKKEEPING_FIELDS = frozenset({"id", "created_at", "source", "produced_by", "status"})
LARGE_SOURCE_WARNING_BYTES = 128 * 1024


class _DuplicateJsonKeyError(ValueError):
    """Raised when a JSON object contains duplicate keys at any nesting level."""


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _assert_local_fields_credential_free(
    *,
    source_path: str,
    provenance: str,
    profile_name: str,
    model: str,
) -> None:
    for field_name, field_value in (
        ("source_path", source_path),
        ("provenance", provenance),
        ("profile_name", profile_name),
        ("model", model),
    ):
        try:
            assert_no_active_secret(field_value)
        except ActiveSecretLeakError:
            raise ProposeInputError(
                f"local_field_contains_credential: {field_name} contains an active credential"
            ) from None


def _reject_credential_leak(vault: Path, byte_length: int, sha256_hex: str) -> None:
    _write_rejection(
        vault,
        "model_output_contains_credential",
        {
            "reason": "model_output_contains_credential",
            "byte_length": byte_length,
            "sha256": sha256_hex,
        },
    )


def _reject_duplicate_json_key(vault: Path, byte_length: int, sha256_hex: str) -> None:
    _write_rejection(
        vault,
        "duplicate_json_key",
        {
            "reason": "duplicate_json_key",
            "byte_length": byte_length,
            "sha256": sha256_hex,
        },
    )


def _decode_json_strict_keys(raw_text: str) -> Any:
    """Decode JSON rejecting duplicate keys at every nesting level.

    Inspects every decoded key and value (including shadowed duplicates) for active
    credentials before raising ``_DuplicateJsonKeyError``.
    """
    seen_values: list[Any] = []
    has_dup = False

    def _pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        nonlocal has_dup
        obj: dict[str, Any] = {}
        for key, value in pairs:
            seen_values.append(key)
            seen_values.append(value)
            if key in obj:
                has_dup = True
            obj[key] = value
        return obj

    decoded = json.loads(raw_text, object_pairs_hook=_pairs_hook)
    if has_dup:
        assert_no_active_secret(raw_text, seen_values)
        raise _DuplicateJsonKeyError("duplicate_json_key")
    return decoded


def _reject_schema_invalid(root: Path, raw_out_bytes: bytes, error_paths: list[str]) -> None:
    _write_rejection(
        root,
        "schema_invalid",
        {
            "reason": "schema_invalid",
            "status_code": 200,
            "content_type": "application/json",
            "byte_length": len(raw_out_bytes),
            "sha256": hashlib.sha256(raw_out_bytes).hexdigest(),
            "error_paths": error_paths,
        },
    )


def _validate_selected_proposal(
    root: Path,
    raw_response: str,
    *,
    parsed: Any = _UNPARSED,
    proposal_id: str,
    raw_rel_path: str,
    raw_sha: str,
    profile_key: str,
    model: str,
    prompt_sha: str,
) -> tuple[dict[str, Any], list[Any], str]:
    raw_out_bytes = raw_response.encode("utf-8")
    raw_out_sha = hashlib.sha256(raw_out_bytes).hexdigest()
    decoded = parsed
    if decoded is _UNPARSED:
        try:
            decoded = _decode_json_strict_keys(raw_response)
        except ActiveSecretLeakError:
            _reject_credential_leak(root, len(raw_out_bytes), raw_out_sha)
            raise ProposeRuntimeError(
                "model_output_contains_credential: model response contained an active credential"
            ) from None
        except _DuplicateJsonKeyError:
            _reject_duplicate_json_key(root, len(raw_out_bytes), raw_out_sha)
            raise ProposeRuntimeError(
                "duplicate_json_key: model response contained duplicate JSON keys"
            ) from None
        except (ValueError, RecursionError):
            decoded = _UNPARSED
    try:
        assert_no_active_secret(raw_response, None if decoded is _UNPARSED else decoded)
    except ActiveSecretLeakError:
        _reject_credential_leak(root, len(raw_out_bytes), raw_out_sha)
        raise ProposeRuntimeError(
            "model_output_contains_credential: model response contained an active credential"
        ) from None
    if decoded is _UNPARSED or not isinstance(decoded, dict):
        _reject_schema_invalid(root, raw_out_bytes, [""])
        raise ProposeRuntimeError("proposal schema invalid")

    # Discard ONLY the known bookkeeping fields after credential check; any other field fails schema.
    response_body = {
        key: value
        for key, value in decoded.items()
        if key not in _IGNORED_BOOKKEEPING_FIELDS
    }
    resp_error_paths = validate_propose_response_error_paths(response_body)
    if resp_error_paths:
        _reject_schema_invalid(root, raw_out_bytes, resp_error_paths)
        raise ProposeRuntimeError("proposal schema invalid")

    raw_ops = copy.deepcopy(response_body["operations"])
    stamped_ops = copy.deepcopy(raw_ops)
    for op in stamped_ops:
        if isinstance(op, dict) and isinstance(op.get("source_span"), dict):
            op["source_span"]["path"] = raw_rel_path

    candidate: dict[str, Any] = {
        "created_at": _now_utc_iso(),
        "operations": stamped_ops,
    }
    _stamp_proposal(
        candidate,
        proposal_id=proposal_id,
        raw_rel_path=raw_rel_path,
        raw_sha=raw_sha,
        profile_key=profile_key,
        model=model,
        prompt_sha=prompt_sha,
    )
    error_paths = validate_proposal_error_paths(candidate, check_formats=True)
    if error_paths:
        _reject_schema_invalid(root, raw_out_bytes, error_paths)
        raise ProposeRuntimeError("proposal schema invalid")

    normalized_reply = json.dumps({"operations": stamped_ops}, ensure_ascii=False, sort_keys=True)
    # JSON escapes can decode to lone surrogates even when the original text was valid UTF-8.
    if re.search(r"[\ud800-\udfff]", normalized_reply):
        raise ProposeRuntimeError("LLM response contained invalid Unicode")
    try:
        assert_no_active_secret(normalized_reply, candidate)
    except ActiveSecretLeakError:
        norm_bytes = normalized_reply.encode("utf-8")
        _reject_credential_leak(root, len(norm_bytes), hashlib.sha256(norm_bytes).hexdigest())
        raise ProposeRuntimeError(
            "model_output_contains_credential: normalized proposal contained an active credential"
        ) from None
    return candidate, raw_ops, normalized_reply


def _strict_json_equal(left: Any, right: Any) -> bool:
    """Compare JSON values with strict type equality (for example, True != 1, 1 != 1.0)."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        if left.keys() != right.keys():
            return False
        return all(_strict_json_equal(left[k], right[k]) for k in left)
    if isinstance(left, list):
        if len(left) != len(right):
            return False
        return all(_strict_json_equal(a, b) for a, b in zip(left, right, strict=True))
    return left == right


def _proposal_matches(
    saved: dict[str, Any],
    expected: dict[str, Any],
    *,
    legacy_ops: list[Any] | None = None,
) -> bool:
    if not isinstance(saved, dict):
        return False
    if validate_proposal_dict(saved):
        return False
    if saved.get("status") != "pending":
        return False
    if not _strict_json_equal(saved.get("id"), expected["id"]):
        return False
    if not _strict_json_equal(saved.get("source"), expected["source"]):
        return False
    saved_pb = saved.get("produced_by")
    if not isinstance(saved_pb, dict):
        return False
    if not _strict_json_equal(saved_pb.get("model"), expected["produced_by"]["model"]):
        return False
    if not _strict_json_equal(
        saved_pb.get("prompt_version"), expected["produced_by"]["prompt_version"]
    ):
        return False
    if _strict_json_equal(saved.get("operations"), expected["operations"]):
        return True
    if legacy_ops is not None and _strict_json_equal(saved.get("operations"), legacy_ops):
        return True
    return False


def _loads_no_duplicate_keys(raw_text: str) -> Any:
    def _pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj: dict[str, Any] = {}
        for key, value in pairs:
            if key in obj:
                raise _DuplicateJsonKeyError("duplicate_json_key")
            obj[key] = value
        return obj

    return json.loads(raw_text, object_pairs_hook=_pairs_hook)


def _load_existing_proposal(root: Path, proposal_id: str) -> tuple[dict[str, Any] | None, bool]:
    target = root / ".octopus-kb" / "proposals" / f"{proposal_id}.json"
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return None, False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ValidateInputError(
            f"control_tree_unsafe:.octopus-kb/proposals/{proposal_id}.json "
            f"(control_dir_symlink:.octopus-kb/proposals/{proposal_id}.json)"
        )
    try:
        parsed = _loads_no_duplicate_keys(target.read_text(encoding="utf-8"))
    except (ValueError, UnicodeDecodeError, _DuplicateJsonKeyError):
        return None, True
    return (parsed if isinstance(parsed, dict) else None), True


def _staged_part_evidence_exists(root: Path, digest: str) -> bool:
    """Strictly check whether ``.octopus-kb/staging/*/*/<digest>.json`` exists.

    Returns ``False`` only when ``.octopus-kb/staging`` is absent or every directory
    along depth 0/1/2 was enumerated cleanly with no matching record. A present non-directory
    staging root, symlinked staging directory, or any ``OSError`` raises ``ProposeRuntimeError``.
    """
    staging = root / ".octopus-kb" / "staging"
    try:
        st = os.lstat(staging)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise ProposeRuntimeError(f"staging_unreadable: {exc}") from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ProposeRuntimeError("staging_unreadable: .octopus-kb/staging is not a directory")
    if not digest:
        return False

    target_name = f"{digest}.json"
    found_any = False
    try:
        with os.scandir(staging) as it_l1:
            l1_entries = list(it_l1)
    except OSError as exc:
        raise ProposeRuntimeError(f"staging_unreadable: {exc}") from None

    for l1 in l1_entries:
        try:
            st1 = l1.stat(follow_symlinks=False)
        except OSError as exc:
            raise ProposeRuntimeError(f"staging_unreadable: {exc}") from None
        if stat.S_ISLNK(st1.st_mode):
            raise ProposeRuntimeError(f"staging_unreadable: symlink in staging ({l1.name})")
        if not stat.S_ISDIR(st1.st_mode):
            continue
        try:
            with os.scandir(l1.path) as it_l2:
                l2_entries = list(it_l2)
        except OSError as exc:
            raise ProposeRuntimeError(f"staging_unreadable: {exc}") from None
        for l2 in l2_entries:
            try:
                st2 = l2.stat(follow_symlinks=False)
            except OSError as exc:
                raise ProposeRuntimeError(f"staging_unreadable: {exc}") from None
            if stat.S_ISLNK(st2.st_mode):
                raise ProposeRuntimeError(f"staging_unreadable: symlink in staging ({l2.name})")
            if not stat.S_ISDIR(st2.st_mode):
                continue
            candidate = Path(l2.path) / target_name
            try:
                cst = os.lstat(candidate)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise ProposeRuntimeError(f"staging_unreadable: {exc}") from None
            if not stat.S_ISREG(cst.st_mode):
                raise ProposeRuntimeError(
                    f"staging_unreadable: non-regular staging record {candidate.name}"
                )
            try:
                with open(candidate, "rb") as fh:
                    fh.read(1)
            except OSError as exc:
                raise ProposeRuntimeError(f"staging_unreadable: {exc}") from None
            found_any = True
    return found_any


def _source_requires_lineage(root: Path, canonical: str | None) -> bool:
    if canonical is None:
        return False
    if is_revision_tree(canonical):
        return True
    if canonical.startswith(".octopus-kb/part-propose/"):
        digest = Path(canonical).name.removesuffix(".md")
        has_staged = _staged_part_evidence_exists(root, digest)
        try:
            binding = trusted_part_binding(root, canonical)
        except UnicodeDecodeError as exc:
            raise ProposeRuntimeError(f"staging_unreadable: {exc}") from None
        if has_staged and binding is None:
            raise ProposeRuntimeError(
                f"staging_unreadable: staged record for {digest} has no trusted binding"
            )
        return binding is not None
    try:
        return trusted_part_binding(root, canonical) is not None
    except UnicodeDecodeError as exc:
        raise ProposeRuntimeError(f"staging_unreadable: {exc}") from None


def _stamp_proposal(
    proposal: dict,
    *,
    proposal_id: str,
    raw_rel_path: str,
    raw_sha: str,
    profile_key: str,
    model: str,
    prompt_sha: str,
) -> None:
    proposal["id"] = proposal_id
    proposal["source"] = {
        "kind": "raw_file",
        "path": raw_rel_path,
        "sha256": raw_sha,
    }
    proposal["produced_by"] = {
        "provider_profile": profile_key,
        "model": model,
        "prompt_version": f"prompts/propose.md@sha256:{prompt_sha}",
    }
    proposal["status"] = "pending"


_PART_DIGEST_RE = re.compile(r"[0-9a-f]{64}")


def propose_from_part(part: dict, vault: Path, *, profile_name: str | None = None) -> ProposeResult:
    """Propose one envelope part. The prompt contains that part and no others.

    The caller digest is recomputed and compared to the staged part before
    any raw file is written and before a model is called.
    """
    root = resolve_vault(vault)
    try:
        check_control_tree(root)
    except ValidateInputError as exc:
        raise ProposeInputError(str(exc)) from exc
    if not isinstance(part, dict):
        raise ProposeInputError("part_digest_mismatch")
    claimed = part.get("part_digest")
    if not isinstance(claimed, str) or not _PART_DIGEST_RE.fullmatch(claimed):
        raise ProposeInputError("part_digest_mismatch")
    relpath = f".octopus-kb/part-propose/{claimed}.md"
    has_staged = _staged_part_evidence_exists(root, claimed)
    try:
        binding = trusted_part_binding(root, relpath, proposed=part)
    except PartBindingError as exc:
        raise ProposeInputError(exc.reason) from exc
    except UnicodeDecodeError as exc:
        raise ProposeRuntimeError(f"staging_unreadable: {exc}") from None
    if has_staged and binding is None:
        raise ProposeRuntimeError(
            f"staging_unreadable: staged record for {claimed} has no trusted binding"
        )
    source_rel = binding.raw_path if binding is not None else relpath
    source_candidate = root / source_rel
    try:
        rel_parts = Path(source_rel).parts
        if len(rel_parts) >= 2 and rel_parts[0] == ".octopus-kb":
            require_control_dir(root, *rel_parts[1:-1], create=True)
        else:
            require_control_dir(root, "part-propose", create=True)
    except ValidateInputError as exc:
        raise ProposeInputError(str(exc)) from exc
    if source_candidate.is_symlink():
        raise ProposeInputError("unmanaged_part")
    require_inside(root, source_candidate.parent)
    source = require_inside(root, source_candidate)
    if binding is None:
        payload = str(part.get("body") or "").encode("utf-8")
        provenance = claimed
    else:
        payload = binding.raw_bytes
        provenance = str(binding.part.get("part_digest") or claimed)
    atomic_write_bytes(source, payload)
    fsync_dir(source.parent)
    if managed_source(root, source) is None:
        raise ProposeInputError("unmanaged_part")
    return propose_from_raw(
        source,
        root,
        profile_name=profile_name,
        provenance=provenance,
        _require_lineage=(binding is not None),
    )


def _identity_response_format(
    *,
    send_temperature: bool,
    json_mode: str,
    max_output_tokens: int,
) -> dict[str, Any]:
    """Return the identity object passed to ``controls.request_digest``.

    Default settings keep the exact legacy ``{"type": "json_object"}`` shape so
    saved replies and proposal IDs stay valid without touching ``controls.py``.
    Non-default settings are included injectively so replies never replay across them.
    """
    if (
        send_temperature == DEFAULT_SEND_TEMPERATURE
        and json_mode == DEFAULT_JSON_MODE
        and max_output_tokens == DEFAULT_MAX_OUTPUT_TOKENS
    ):
        return {"type": "json_object"}
    ident: dict[str, Any] = {}
    if json_mode == "json_object":
        ident["type"] = "json_object"
    else:
        ident["json_mode"] = json_mode
    if send_temperature != DEFAULT_SEND_TEMPERATURE:
        ident["send_temperature"] = send_temperature
    if max_output_tokens != DEFAULT_MAX_OUTPUT_TOKENS:
        ident["max_output_tokens"] = max_output_tokens
    return ident


def _request_proposal_json(
    client: ChatClient,
    prompt: str,
    vault: Path,
    *,
    provenance: str,
    prompt_digest: str,
    endpoint: str,
    model: str,
    profile_name: str = "default",
    source_sha256: str | None = None,
    raw_body: str = "",
    raw_rel_path: str | None = None,
    catalog_text: str = "",
    max_catalog_bytes: int = 0,
    prompt_segments: tuple[str, str, str] | None = None,
    budget=None,
    policy=None,
    send_temperature: bool = DEFAULT_SEND_TEMPERATURE,
    json_mode: str = DEFAULT_JSON_MODE,
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
) -> tuple[Any, str, str, bool, int, str, str, str]:
    base_messages = [{"role": "user", "content": prompt}]
    messages = list(base_messages)
    if budget is None or policy is None:
        try:
            budget = budget or load_budget()
            policy = policy or load_policy()
        except (PolicyError, ValueError) as exc:
            raise ProposeInputError(str(exc)) from None
    last_body_len = 0
    last_body_sha = hashlib.sha256(b"").hexdigest()
    response_format = _identity_response_format(
        send_temperature=send_temperature,
        json_mode=json_mode,
        max_output_tokens=max_output_tokens,
    )
    wire_response_format = {"type": "json_object"} if json_mode == "json_object" else None
    store = InterpretationStore(vault)
    large_warned = [False]
    display_path = raw_rel_path or provenance
    for attempt in range(1, 3):
        sent = _controlled_send(
            client,
            messages,
            cache_messages=base_messages,
            vault=vault,
            budget=budget,
            policy=policy,
            provenance=provenance,
            prompt_digest=prompt_digest,
            endpoint=endpoint,
            model=model,
            profile_name=profile_name,
            response_format=response_format,
            wire_response_format=wire_response_format,
            send_temperature=send_temperature,
            json_mode=json_mode,
            max_output_tokens=max_output_tokens,
            source_path=provenance,
            source_sha256=source_sha256,
            raw_body=raw_body,
            display_source_path=display_path,
            large_warned=large_warned,
            catalog_text=catalog_text,
            max_catalog_bytes=max_catalog_bytes,
            prompt_segments=prompt_segments,
        )
        if sent.replayed:
            return _UNPARSED, sent.content, sent.key, True, attempt, sent.base_digest, sent.attempt_digest, sent.served_model
        parsed = _UNPARSED
        if sent.content:
            raw_bytes = sent.content.encode("utf-8")
            raw_sha_hex = hashlib.sha256(raw_bytes).hexdigest()
            try:
                parsed = _decode_json_strict_keys(sent.content)
            except ActiveSecretLeakError:
                _reject_credential_leak(vault, len(raw_bytes), raw_sha_hex)
                raise ProposeRuntimeError(
                    "model_output_contains_credential: model response contained an active credential"
                ) from None
            except _DuplicateJsonKeyError:
                _reject_duplicate_json_key(vault, len(raw_bytes), raw_sha_hex)
                raise ProposeRuntimeError(
                    "duplicate_json_key: model response contained duplicate JSON keys"
                ) from None
            except (ValueError, RecursionError):
                pass
        if parsed is not _UNPARSED:
            return parsed, sent.content, sent.key, False, attempt, sent.base_digest, sent.attempt_digest, sent.served_model
        store.record_attempt(
            sent.key,
            provenance=provenance,
            request_digest_hex=sent.attempt_digest,
            attempt=attempt,
            served_model=sent.served_model,
            reason="non_json",
        )
        raw_non_json = sent.content.encode("utf-8")
        last_body_len = sent.body_length if sent.body_length is not None else len(raw_non_json)
        last_body_sha = sent.body_sha256 or hashlib.sha256(raw_non_json).hexdigest()
        if attempt == 1:
            messages = [*base_messages, {"role": "user", "content": _retry_schema_reminder()}]
            continue
        _write_rejection(
            vault,
            "llm_non_json",
            {
                "reason": "llm_non_json",
                "status_code": 200,
                "content_type": "application/json",
                "byte_length": last_body_len,
                "sha256": last_body_sha,
                "attempts": 2,
            },
        )
        raise ProposeRuntimeError("LLM returned non-JSON output")
    raise ProposeRuntimeError("LLM returned non-JSON output")


_UNSET = object()


def _controlled_send(
    client: ChatClient,
    messages: list[dict],
    *,
    cache_messages: list[dict],
    vault: Path,
    budget,
    policy,
    provenance: str,
    prompt_digest: str,
    endpoint: str,
    model: str,
    profile_name: str = "default",
    response_format: dict,
    source_path: str,
    source_sha256: str | None = None,
    raw_body: str = "",
    display_source_path: str | None = None,
    large_warned: list[bool] | None = None,
    catalog_text: str = "",
    max_catalog_bytes: int = 0,
    prompt_segments: tuple[str, str, str] | None = None,
    wire_response_format: Any = _UNSET,
    send_temperature: bool = DEFAULT_SEND_TEMPERATURE,
    json_mode: str = DEFAULT_JSON_MODE,
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
) -> _Send:
    base = _bind_request(
        policy,
        endpoint=endpoint,
        model=model,
        messages=cache_messages,
        provenance=provenance,
        prompt_digest=prompt_digest,
        response_format=response_format,
        source_sha256=source_sha256,
    )
    if not base.decision.allowed:
        denial_msg = _policy_denial_message(
            base.decision.disposition,
            profile_name=profile_name,
            endpoint=endpoint,
            model=model,
        )
        _defer(vault, base.decision.disposition, 0, source_path, diagnostic=denial_msg, message=denial_msg)
    store = InterpretationStore(vault)
    cached = store.lookup(base.key)
    if isinstance(cached, str):
        winner = store.read_winner(base.key)
        return _Send(
            cached,
            base.key,
            True,
            base.digest,
            base.digest,
            str(winner.get("served_model") or "") if winner else "",
        )
    if messages == cache_messages:
        bound = base
    else:
        bound = _bind_request(
            policy,
            endpoint=endpoint,
            model=model,
            messages=messages,
            provenance=provenance,
            prompt_digest=prompt_digest,
            response_format=response_format,
            source_sha256=source_sha256,
        )
        if not bound.decision.allowed:
            denial_msg = _policy_denial_message(
                bound.decision.disposition,
                profile_name=profile_name,
                endpoint=endpoint,
                model=model,
            )
            _defer(vault, bound.decision.disposition, 0, source_path, diagnostic=denial_msg, message=denial_msg)
    redacted = bound.redacted
    decision = bound.decision
    lines_ok, expected_lines, actual_lines, catalog_ok, catalog_bytes = _check_redaction_line_preservation(
        policy,
        endpoint=endpoint,
        model=model,
        raw_body=raw_body,
        catalog_text=catalog_text,
        max_catalog_bytes=max_catalog_bytes,
        redacted_messages=redacted,
        prompt_segments=prompt_segments,
    )
    if not lines_ok:
        if actual_lines is None:
            detail = (
                "redaction_changes_lines: source boundary in redacted prompt could not be verified; "
                "source_span line numbers may not match the original file"
            )
        else:
            detail = (
                f"redaction_changes_lines: source line count changed from {expected_lines} to {actual_lines}; "
                "source_span line numbers would not match the original file"
            )
        _defer(
            vault,
            "redaction_changes_lines",
            len(raw_body.encode("utf-8")),
            source_path,
            diagnostic=detail,
            message=detail,
        )
    if not catalog_ok:
        detail = (
            f"catalog_cap_exceeded: redacted catalog ({catalog_bytes} bytes) exceeds "
            f"propose.max_catalog_bytes ({max_catalog_bytes})"
        )
        _defer(
            vault,
            "catalog_cap_exceeded",
            catalog_bytes,
            source_path,
            diagnostic=detail,
            message=detail,
        )
    accounted_schema = (
        ({"type": "json_object"} if json_mode == "json_object" else None)
        if wire_response_format is _UNSET
        else wire_response_format
    )
    measured = accounted_input(
        [item["content"] for item in redacted],
        accounted_schema,
        [],
        decision.accounting or {},
    )
    output_allowance = max_output_tokens
    reservation = Reservation(calls=1, input_tokens=measured, output_tokens=output_allowance, images=0)
    request = ChatRequest(
        messages=redacted,
        json_object=(json_mode == "json_object"),
        temperature=(0.1 if send_temperature else None),
        max_tokens=output_allowance,
    )
    attempts = client.max_retries + 1
    last_error: LLMError | None = None
    for attempt in range(attempts):
        exceeded = budget.reserve(reservation)
        if exceeded is not None:
            if last_error is not None:
                _defer(
                    vault,
                    "budget_exhausted",
                    measured + output_allowance,
                    source_path,
                    diagnostic=last_error.persisted_summary(),
                    upstream=last_error.persisted_meta() or None,
                )
            reason = "oversized_prompt" if exceeded in {"input_tokens", "output_tokens", "images"} else "budget_exhausted"
            _defer(vault, reason, measured + output_allowance, source_path)
        if large_warned is not None and not large_warned[0]:
            source_utf8_bytes = len(raw_body.encode("utf-8"))
            if source_utf8_bytes > LARGE_SOURCE_WARNING_BYTES:
                large_warned[0] = True
                shown_path = safe_diag(display_source_path or source_path, limit=256)
                print(
                    f"warning: large source {shown_path} ({source_utf8_bytes} bytes UTF-8, over 128 KiB); "
                    "a model with a smaller context may ignore part of the text without saying so "
                    "(set budget.input_tokens in OCTOPUS_KB_MODEL_POLICY to enforce a hard limit)",
                    file=sys.stderr,
                )
        try:
            response = client.chat(request, retries=0)
        except LLMCredentialLeakError as exc:
            budget.settle(reservation, None, timeout=True)
            _reject_credential_leak(
                vault,
                exc.body_length if exc.body_length is not None else 0,
                exc.body_sha256 or hashlib.sha256(b"").hexdigest(),
            )
            raise
        except LLMInvalidOutputError as exc:
            budget.settle(reservation, _observed_usage(exc, reservation))
            return _Send(
                "",
                base.key,
                False,
                base.digest,
                bound.digest,
                "",
                body_length=exc.body_length,
                body_sha256=exc.body_sha256,
            )
        except LLMOutputTruncatedError as exc:
            # Settle usage and verify the served model before reporting the cutoff.
            response = exc
        except (LLMRateLimitError, LLMNetworkError) as exc:
            budget.settle(reservation, None, timeout=True)
            last_error = exc
            if not getattr(exc, "retryable", True) or attempt == attempts - 1:
                raise
            llm_mod._sleep(llm_mod._retry_delay(attempt))
            continue
        except LLMError:
            budget.settle(reservation, None, timeout=True)
            raise
        budget.settle(reservation, _observed_usage(response, reservation))
        raw_served = response.model
        if not is_valid_served_model(raw_served):
            safe_endpoint = sanitize_endpoint(endpoint)
            safe_profile = safe_diag(profile_name, limit=128)
            safe_requested = sanitize_served_model(model)
            raise LLMError(
                f"served_model_invalid: profile '{safe_profile}' ({safe_endpoint}) requested model "
                f"'{safe_requested}', but the provider returned an invalid model identifier "
                f"({INVALID_SERVED_MODEL})"
            ) from None
        if raw_served != model or policy._entry(endpoint, raw_served, None) is None:
            safe_endpoint = sanitize_endpoint(endpoint)
            safe_profile = safe_diag(profile_name, limit=128)
            safe_requested = sanitize_served_model(model)
            snippet = _allowlist_snippet(safe_profile, safe_endpoint, raw_served)
            raise LLMError(
                f"served_model_mismatch: profile '{safe_profile}' ({safe_endpoint}) requested model "
                f"'{safe_requested}', but the provider served '{raw_served}'. "
                f"To allow the served model, update the profile's model to '{raw_served}' "
                f"and allowlist it via OCTOPUS_KB_MODEL_POLICY='{snippet}'"
            ) from None
        if isinstance(response, LLMOutputTruncatedError):
            safe_profile = safe_diag(profile_name, limit=128)
            raise LLMOutputTruncatedError(
                f"LLM response was cut off at max_output_tokens ({output_allowance}); "
                f"raise max_output_tokens under [llm.profiles.{safe_profile}] in .octopus-kb/config.toml",
                status_code=response.status_code,
                content_type=response.content_type,
                body_length=response.body_length,
                body_sha256=response.body_sha256,
                model=raw_served,
                max_tokens=output_allowance,
                input_tokens=response.input_tokens,
                output_tokens=response.output_tokens,
            ) from None
        return _Send(response.content, base.key, False, base.digest, bound.digest, raw_served)
    if last_error is not None:
        raise last_error
    raise LLMError("LLM request failed")


@dataclass(frozen=True)
class _Bound:
    decision: Any
    redacted: list[dict]
    digest: str
    key: str


def _bind_request(
    policy,
    *,
    endpoint: str,
    model: str,
    messages: list[dict],
    provenance: str,
    prompt_digest: str,
    response_format: dict,
    source_sha256: str | None = None,
) -> _Bound:
    decision = policy.apply(
        endpoint=endpoint,
        model=model,
        texts=[str(item["content"]) for item in messages],
    )
    if not decision.allowed:
        return _Bound(decision, [], "", "")
    redacted = [
        {"role": item["role"], "content": text}
        for item, text in zip(messages, decision.texts, strict=True)
    ]
    digest = request_digest(redacted, response_format)
    key = interpretation_key(
        tenant=deployment_tenant(),
        provenance=provenance,
        endpoint=endpoint,
        model=model,
        prompt_version_digest=prompt_digest,
        request_digest_hex=digest,
        policy_digest=policy.digest,
        source_sha256=source_sha256,
    )
    return _Bound(decision, redacted, digest, key)


def _observed_usage(response, reserved: Reservation) -> Reservation | None:
    """Provider token counts. An unknown dimension keeps its reservation."""
    input_tokens = llm_mod._usage_count(response.input_tokens)
    output_tokens = llm_mod._usage_count(response.output_tokens)
    if input_tokens is None and output_tokens is None:
        return None
    return Reservation(
        calls=1,
        input_tokens=reserved.input_tokens if input_tokens is None else input_tokens,
        output_tokens=reserved.output_tokens if output_tokens is None else output_tokens,
        images=reserved.images,
    )


def _allowlist_snippet(profile_name: str, endpoint: str, model: str) -> str:
    safe_endpoint = sanitize_endpoint(endpoint).rstrip("/")
    doc = {
        "endpoints": [
            {
                "name": profile_name,
                "base_url": safe_endpoint,
                "model": model,
                "accounting": {
                    "byte_bounded": True,
                    "per_message_overhead": 8,
                    "per_request_overhead": 16,
                    "image_cost": 1105,
                    "max_image_dimension": 2048,
                },
            }
        ]
    }
    return json.dumps(doc, ensure_ascii=False)


def _policy_denial_message(
    disposition: str,
    *,
    profile_name: str,
    endpoint: str,
    model: str,
) -> str:
    safe_endpoint = sanitize_endpoint(endpoint)
    snippet = _allowlist_snippet(profile_name, safe_endpoint, model)
    if disposition == "accounting_unavailable":
        return (
            f"accounting_unavailable: profile '{profile_name}' ({safe_endpoint} / {model}) "
            f"is missing byte-bounded accounting in OCTOPUS_KB_MODEL_POLICY. "
            f"To allow this pair, set OCTOPUS_KB_MODEL_POLICY='{snippet}'"
        )
    return (
        f"policy_denied: profile '{profile_name}' ({safe_endpoint} / {model}) "
        f"is not allowlisted in OCTOPUS_KB_MODEL_POLICY. "
        f"To allow this pair, set OCTOPUS_KB_MODEL_POLICY='{snippet}'"
    )


def _defer(
    vault: Path,
    reason: str,
    measured_size: int,
    source_path: str,
    diagnostic: str | None = None,
    message: str | None = None,
    upstream: dict[str, Any] | None = None,
) -> None:
    directory = require_control_dir(vault, "deferred", create=True)
    proposal_id = "deferred-" + uuid.uuid4().hex[:16]
    payload: dict[str, Any] = {
        "id": proposal_id,
        "kind": "deferred_request",
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "reason": reason,
        "measured_size": measured_size,
        "operations": [],
        "source": {"kind": "propose", "path": source_path},
        "status": "deferred",
    }
    safe_diagnostic = safe_diag(diagnostic, limit=None) if diagnostic else None
    safe_message = safe_diag(message, limit=None) if message else None
    if safe_diagnostic:
        payload["diagnostic"] = safe_diagnostic
    if upstream:
        payload["upstream"] = upstream
    target = directory / f"{proposal_id}.json"
    atomic_write_bytes(target, (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    fsync_dir(directory)
    raise ProposeDeferred(
        reason,
        measured_size,
        target.relative_to(vault.resolve()).as_posix(),
        message=safe_message,
    )


def _retry_schema_reminder() -> str:
    schema = _response_schema_path().read_text(encoding="utf-8")
    return (
        "<retry-schema-reminder>\n"
        "Your previous response was not valid JSON. Return only a single JSON "
        "object matching this propose-response schema, without markdown fences or prose.\n\n"
        f"{schema}\n"
        "</retry-schema-reminder>"
    )


def _check_redaction_line_preservation(
    policy,
    *,
    endpoint: str,
    model: str,
    raw_body: str,
    catalog_text: str,
    max_catalog_bytes: int,
    redacted_messages: list[dict],
    prompt_segments: tuple[str, str, str] | None,
) -> tuple[bool, int, int | None, bool, int]:
    expected_lines = len(raw_body.splitlines())
    if prompt_segments is not None and redacted_messages:
        part0, part1, part2 = prompt_segments
        check = policy.apply(
            endpoint=endpoint,
            model=model,
            texts=[raw_body, catalog_text, part0, part1, part2],
        )
        if not check.allowed:
            return False, expected_lines, None, True, 0
        r_raw, r_cat, r_p0, r_p1, r_p2 = check.texts
        raw_lines = len(r_raw.splitlines())
        cat_bytes = len(r_cat.encode("utf-8"))
        cat_ok = (cat_bytes == 0) if max_catalog_bytes <= 0 else (cat_bytes <= max_catalog_bytes)
        if raw_lines != expected_lines:
            return False, expected_lines, raw_lines, cat_ok, cat_bytes
        final_msg = str(redacted_messages[0].get("content") or "")
        if final_msg == r_p0 + r_raw + r_p1 + r_cat + r_p2:
            return True, expected_lines, raw_lines, cat_ok, cat_bytes
        tail = r_p1 + r_cat + r_p2
        if (
            final_msg.startswith(r_p0)
            and final_msg.endswith(tail)
            and len(final_msg) >= len(r_p0) + len(tail)
        ):
            transmitted_raw = final_msg[len(r_p0) : len(final_msg) - len(tail)]
            actual_lines = len(transmitted_raw.splitlines())
            return actual_lines == expected_lines, expected_lines, actual_lines, cat_ok, cat_bytes
        return False, expected_lines, None, cat_ok, cat_bytes
    check = policy.apply(endpoint=endpoint, model=model, texts=[raw_body, catalog_text])
    if not check.allowed:
        return False, expected_lines, None, True, 0
    r_raw, r_cat = check.texts
    actual_lines = len(r_raw.splitlines())
    cat_bytes = len(r_cat.encode("utf-8"))
    cat_ok = (cat_bytes == 0) if max_catalog_bytes <= 0 else (cat_bytes <= max_catalog_bytes)
    return actual_lines == expected_lines, expected_lines, actual_lines, cat_ok, cat_bytes


def _render_page_rules() -> str:
    schema = json.loads(_page_meta_schema_path().read_text(encoding="utf-8"))
    required = ", ".join(str(field) for field in (schema.get("required") or []))
    props = schema.get("properties") or {}
    lines = [f"- Required frontmatter fields: {required}."]
    for field in ("type", "role", "layer", "status"):
        enum_vals = props.get(field, {}).get("enum") or []
        if enum_vals:
            joined = ", ".join(str(v) for v in enum_vals)
            lines.append(f"- Allowed `{field}` values: {joined}.")
    lines.extend(
        [
            "- A wiki page (`layer: wiki`) needs a non-empty one-line `summary`.",
            "- Write new pages under `wiki/`.",
            "- Do not create a page that already exists in the catalog.",
            "- Use `add_alias` only when the source uses a different name for an existing page.",
        ]
    )
    return "\n".join(lines)


def _render_prompt_segments(
    template: str, values: dict[str, str]
) -> tuple[str, tuple[str, str, str] | None]:
    raw_split = re.split(r"\{\{\s*raw_body\s*\}\}", template, maxsplit=1)
    if len(raw_split) == 2:
        cat_split = re.split(r"\{\{\s*existing_catalog\s*\}\}", raw_split[1], maxsplit=1)
        if len(cat_split) == 2:
            raw_body = values.get("raw_body", "")
            sep = "\n" if (raw_body and not raw_body.endswith("\n")) else ""
            part0 = _render_template(raw_split[0], values)
            part1 = sep + _render_template(cat_split[0], values)
            part2 = _render_template(cat_split[1], values)
            full = part0 + raw_body + part1 + values.get("existing_catalog", "") + part2
            return full, (part0, part1, part2)
    return _render_template(template, values), None


def _validate_inputs(raw_file: Path, vault: Path) -> None:
    if not vault.exists():
        raise ProposeInputError(f"Vault does not exist: {vault}")
    if not vault.is_dir():
        raise ProposeInputError(f"Vault is not a directory: {vault}")
    if not raw_file.exists():
        raise ProposeInputError(f"Raw file does not exist: {raw_file}")
    if not raw_file.is_file():
        raise ProposeInputError(f"Raw file is not a file: {raw_file}")


def _relative_path(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _render_template(template: str, values: dict[str, str]) -> str:
    def replace(match: re.Match[str]) -> str:
        return values.get(match.group(1).strip(), "")

    return re.sub(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}", replace, template)


def _write_rejection(vault: Path, suffix: str, payload: dict[str, Any]) -> Path:
    directory = require_control_dir(vault, "rejections", create=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
    target = directory / f"{timestamp}-{suffix}.json"
    content = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    atomic_write_bytes(target, content)
    fsync_dir(directory)
    return target


def _prompt_path():
    return files("octopus_kb_compound").joinpath("_prompts", "propose.md")


def _proposal_schema_path():
    return files("octopus_kb_compound").joinpath("_schemas", "llm", "proposal.json")


def _response_schema_path():
    return files("octopus_kb_compound").joinpath("_schemas", "llm", "propose-response.json")


def _page_meta_schema_path():
    return files("octopus_kb_compound").joinpath("_schemas", "page-meta.json")
