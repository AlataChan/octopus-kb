"""Declarative YAML rule evaluation for proposal safety gates.

`schema.proposal_invalid` is evaluated before any `applies_to` filtering so an
unsupported operation such as `delete_page` cannot bypass the validator chain.
"""

from __future__ import annotations

import json
import math
import string
import unicodedata
from dataclasses import dataclass, field
from importlib.resources import files
from pathlib import Path, PurePosixPath
from typing import Any

import errno
import jsonschema
import yaml

from octopus_kb_compound.links import normalize_page_name
from octopus_kb_compound.proposals import validate_proposal_dict
from octopus_kb_compound.resolver import (
    VaultRootError,
    contained_destination,
    find_inconsistent_dir_case,
    is_canonical_rel_path,
)
from octopus_kb_compound.schema import validate_frontmatter


SUPPORTED_OPS = {"create_page", "add_alias", "append_log"}
SUPPORTED_PRIMITIVES = {
    "op_count",
    "any_op_confidence_below",
    "vault_has_canonical_key_for_new_page",
    "proposal_schema_invalid",
    "new_frontmatter_schema_invalid",
    "op_target_outside_vault",
    "op_target_in_forbidden_area",
    "op_target_exists",
    "op_target_noncanonical",
    "op_target_inconsistent_dir_case",
}
VERDICT_RANK = {"pass": 0, "downgrade": 1, "defer": 2, "reject": 3}
FORBIDDEN_ROOTS = {".octopus-kb", ".git", ".venv"}
_DUMMY_TEMPLATE_CONTEXT = {
    "op_count": 0,
    "noncanonical_path": "",
    "inconsistent_dir_case": "",
}
SUPPORTED_TEMPLATE_FIELDS = frozenset(_DUMMY_TEMPLATE_CONTEXT)


class _UniqueKeySafeLoader(yaml.SafeLoader):
    """PyYAML SafeLoader subclass that rejects duplicate or unhashable mapping keys."""


def _construct_unique_mapping(
    loader: _UniqueKeySafeLoader,
    node: yaml.MappingNode,
    deep: bool = False,
) -> dict[Any, Any]:
    loader.flatten_mapping(node)
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            already = key in mapping
        except TypeError as exc:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                "found unhashable key",
                key_node.start_mark,
            ) from exc
        if already:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"found duplicate key {key!r}",
                key_node.start_mark,
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeySafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)


class RuleSchemaError(ValueError):
    """Raised when a declarative rule file is not supported by the v1 DSL."""


@dataclass(frozen=True)
class VaultState:
    canonical_keys: set[str]
    page_titles: set[str]
    vault_root: Path | None = None
    existing_paths: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Rule:
    id: str
    applies_to: list[str]
    check: dict[str, Any]
    verdict: str
    reason_template: str
    description: str | None = None
    downgrade_to: str | None = None
    human_overridable: bool = False


@dataclass(frozen=True)
class RuleResult:
    rule_id: str
    verdict: str
    reason: str


@dataclass
class Verdict:
    final: str
    rule_results: list[RuleResult]
    overridden_rules: list[str] = field(default_factory=list)


def load_rules(builtin_path: Any, user_rules_path: Path | None = None) -> list[Rule]:
    rules = _load_rule_file(builtin_path)
    if user_rules_path is not None:
        rules.extend(_load_rule_file(Path(user_rules_path)))
    return rules


def evaluate_chain(
    proposal: dict[str, Any],
    vault: VaultState,
    rules: list[Rule],
    *,
    human_override: bool = False,
    allowed_override_ids: set[str] | None = None,
) -> Verdict:
    results: list[RuleResult] = []
    overridden: list[str] = []

    for rule in _schema_first(rules):
        if not _rule_applies(rule, proposal):
            continue
        if not all(_primitive_fires(name, value, proposal, vault) for name, value in rule.check.items()):
            continue

        if (
            human_override
            and rule.human_overridable
            and rule.verdict in {"downgrade", "defer"}
            and (allowed_override_ids is None or rule.id in allowed_override_ids)
        ):
            overridden.append(rule.id)
            continue

        if rule.verdict == "pass":
            continue
        context = _evaluation_context(proposal, vault)
        results.append(
            RuleResult(
                rule_id=rule.id,
                verdict=rule.verdict,
                reason=_render_reason(rule.reason_template, context),
            )
        )

    final = "pass"
    for result in results:
        if VERDICT_RANK[result.verdict] > VERDICT_RANK[final]:
            final = result.verdict
    return Verdict(final=final, rule_results=results, overridden_rules=overridden)


def _schema_first(rules: list[Rule]) -> list[Rule]:
    schema_rules = [rule for rule in rules if "proposal_schema_invalid" in rule.check]
    other_rules = [rule for rule in rules if "proposal_schema_invalid" not in rule.check]
    return schema_rules + other_rules


def _rule_applies(rule: Rule, proposal: dict[str, Any]) -> bool:
    if "proposal_schema_invalid" in rule.check:
        return True
    ops = proposal.get("operations", [])
    if not isinstance(ops, list):
        return False
    return any(isinstance(op, dict) and op.get("op") in rule.applies_to for op in ops)


def _primitive_fires(
    name: str,
    value: Any,
    proposal: dict[str, Any],
    vault: VaultState,
) -> bool:
    if name == "op_count":
        threshold = value.get("gt") if isinstance(value, dict) else None
        return _op_count(proposal) > int(threshold)
    if name == "any_op_confidence_below":
        return any(_confidence(op) < float(value) for op in _ops(proposal))
    if name == "vault_has_canonical_key_for_new_page":
        return bool(value) and _vault_has_canonical_key_for_new_page(proposal, vault)
    if name == "proposal_schema_invalid":
        return bool(value) and bool(validate_proposal_dict(proposal))
    if name == "new_frontmatter_schema_invalid":
        return bool(value) and any(
            validate_frontmatter(op.get("frontmatter", {}))
            for op in _ops(proposal)
            if op.get("op") == "create_page"
        )
    if name == "op_target_outside_vault":
        return bool(value) and any(_target_outside_vault(path, vault) for path in _op_targets(proposal))
    if name == "op_target_in_forbidden_area":
        return bool(value) and any(_target_in_forbidden_area(path, vault) for path in _op_targets(proposal))
    if name == "op_target_exists":
        return bool(value) and _op_target_exists(proposal, vault)
    if name == "op_target_noncanonical":
        return bool(value) and any(not is_canonical_rel_path(path) for path in _op_targets(proposal))
    if name == "op_target_inconsistent_dir_case":
        return bool(value) and (find_inconsistent_dir_case(_op_targets(proposal), vault.vault_root) is not None)
    raise RuleSchemaError(f"unsupported check primitive: {name}")


def _vault_has_canonical_key_for_new_page(proposal: dict[str, Any], vault: VaultState) -> bool:
    for op in _ops(proposal):
        if op.get("op") != "create_page":
            continue
        frontmatter = op.get("frontmatter", {})
        if not isinstance(frontmatter, dict):
            continue
        candidate = frontmatter.get("canonical_name") or frontmatter.get("title")
        if not isinstance(candidate, str):
            continue
        key = normalize_page_name(candidate)
        if key and key in vault.canonical_keys:
            return True
    return False


def _normalize_target_key(path: str) -> str:
    return unicodedata.normalize("NFC", PurePosixPath(path).as_posix()).casefold()


def _op_target_exists(proposal: dict[str, Any], vault: VaultState) -> bool:
    existing_keys = {_normalize_target_key(p) for p in vault.existing_paths}
    seen_creates: set[str] = set()
    for op in _ops(proposal):
        if op.get("op") != "create_page":
            continue
        target = op.get("path")
        if not isinstance(target, str) or not target:
            continue
        key = _normalize_target_key(target)
        if key in seen_creates or key in existing_keys:
            return True
        seen_creates.add(key)
        if vault.vault_root is not None:
            if _disk_target_exists(vault.vault_root, target):
                return True
    return False


def _disk_target_exists(vault_root: Path, target: str) -> bool:
    if "\\" in target:
        return False
    pure = PurePosixPath(target)
    if pure.is_absolute() or ".." in pure.parts or "." in pure.parts:
        return False
    candidate = vault_root.joinpath(*pure.parts)
    try:
        if candidate.is_symlink() or candidate.exists():
            return True
        parent = candidate.parent
        if parent.is_dir() and not parent.is_symlink():
            want = unicodedata.normalize("NFC", candidate.name).casefold()
            for child in parent.iterdir():
                if unicodedata.normalize("NFC", child.name).casefold() == want:
                    return True
    except OSError:
        return False
    return False


def _target_outside_vault(path: str, vault: VaultState | None = None) -> bool:
    if not path or "\\" in path or "\x00" in path:
        return True
    pure = PurePosixPath(path)
    if pure.is_absolute() or ".." in pure.parts or "." in pure.parts or any(part.startswith(".") for part in pure.parts):
        return True
    if vault is not None and vault.vault_root is not None:
        try:
            contained_destination(vault.vault_root, path)
        except VaultRootError as exc:
            if exc.reason in ("outside_root", "symlink_in_path"):
                return True
        except OSError as exc:
            if exc.errno == errno.ENAMETOOLONG:
                return False
            raise
    return False


def _target_in_forbidden_area(path: str, vault: VaultState | None = None) -> bool:
    if not path:
        return False
    pure = PurePosixPath(path)
    parts = pure.parts
    if any(part in FORBIDDEN_ROOTS for part in parts):
        return True
    if len(parts) < 2 or parts[0] != "wiki":
        return True
    if vault is not None and vault.vault_root is not None:
        try:
            contained_destination(vault.vault_root, path)
        except VaultRootError as exc:
            if exc.reason == "outside_wiki":
                return True
        except OSError as exc:
            if exc.errno == errno.ENAMETOOLONG:
                return False
            raise
    return False


def _op_targets(proposal: dict[str, Any]) -> list[str]:
    targets: list[str] = []
    for op in _ops(proposal):
        target = op.get("path") or op.get("target_page")
        if isinstance(target, str):
            targets.append(target)
    return targets


def _ops(proposal: dict[str, Any]) -> list[dict[str, Any]]:
    ops = proposal.get("operations", [])
    if not isinstance(ops, list):
        return []
    return [op for op in ops if isinstance(op, dict)]


def _op_count(proposal: dict[str, Any]) -> int:
    ops = proposal.get("operations", [])
    return len(ops) if isinstance(ops, list) else 0


def _confidence(op: dict[str, Any]) -> float:
    try:
        val = float(op.get("confidence", 1.0))
        return val if math.isfinite(val) else 0.0
    except (TypeError, ValueError):
        return 0.0


def _evaluation_context(proposal: dict[str, Any], vault: VaultState | None = None) -> dict[str, Any]:
    targets = _op_targets(proposal)
    noncanonical = next((p for p in targets if not is_canonical_rel_path(p)), "")
    dir_conflict = find_inconsistent_dir_case(targets, vault.vault_root if vault is not None else None)
    return {
        "op_count": _op_count(proposal),
        "noncanonical_path": noncanonical,
        "inconsistent_dir_case": f"{dir_conflict[0]}|{dir_conflict[1]}" if dir_conflict else "",
    }


def _render_reason(template: str, context: dict[str, Any]) -> str:
    try:
        return template.format(**context)
    except (KeyError, ValueError, TypeError, IndexError, AttributeError):
        return template


def _validate_reason_template(template: str, path: Any) -> None:
    formatter = string.Formatter()
    try:
        parts = list(formatter.parse(template))
    except ValueError as exc:
        raise RuleSchemaError(f"{path}: invalid reason_template syntax: {exc}") from exc
    for _literal, field_name, format_spec, _conversion in parts:
        if field_name is None:
            continue
        if field_name not in SUPPORTED_TEMPLATE_FIELDS:
            raise RuleSchemaError(f"{path}: unsupported reason_template field {field_name!r}")
        if format_spec and ("{" in format_spec or "}" in format_spec):
            raise RuleSchemaError(f"{path}: dynamic format_spec not allowed in reason_template")
    try:
        template.format(**_DUMMY_TEMPLATE_CONTEXT)
    except (KeyError, ValueError, TypeError, IndexError, AttributeError) as exc:
        raise RuleSchemaError(f"{path}: invalid reason_template: {exc}") from exc


def _reject_nonfinite(value: Any, path: Any) -> None:
    active: set[int] = set()
    visited: set[int] = set()
    stack: list[tuple[Any, bool]] = [(value, True)]
    while stack:
        cur, entering = stack.pop()
        if not entering:
            active.discard(id(cur))
            visited.add(id(cur))
            continue
        if isinstance(cur, float) and not math.isfinite(cur):
            raise RuleSchemaError(f"{path}: non-finite numeric value is not allowed in rules")
        if isinstance(cur, (dict, list)):
            obj_id = id(cur)
            if obj_id in active:
                raise RuleSchemaError(f"{path}: cyclic alias structure is not allowed in rules")
            if obj_id in visited:
                continue
            active.add(obj_id)
            stack.append((cur, False))
            if isinstance(cur, dict):
                for k, v in cur.items():
                    stack.append((v, True))
                    stack.append((k, True))
            else:
                for item in cur:
                    stack.append((item, True))


def _load_rule_file(path: Any) -> list[Rule]:
    try:
        raw_bytes = path.read_bytes() if hasattr(path, "read_bytes") else Path(path).read_bytes()
        text = raw_bytes.decode("utf-8", errors="strict")
        data = yaml.load(text, Loader=_UniqueKeySafeLoader)
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ValueError, TypeError, OverflowError) as exc:
        raise RuleSchemaError(f"cannot read rule file {path}: {exc}") from exc
    if data is None:
        data = {}
    _validate_rule_file(data, path)
    return [
        Rule(
            id=str(item["id"]),
            description=item.get("description"),
            applies_to=list(item["applies_to"]),
            check=dict(item["check"]),
            verdict=str(item["verdict"]),
            downgrade_to=item.get("downgrade_to"),
            reason_template=str(item["reason_template"]),
            human_overridable=bool(item.get("human_overridable", False)),
        )
        for item in data["rules"]
    ]


def _validate_rule_file(data: Any, path: Any) -> None:
    _reject_nonfinite(data, path)
    schema_resource = files("octopus_kb_compound").joinpath("_schemas", "rules", "v1.json")
    schema = json.loads(schema_resource.read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(schema)
    errors = sorted(validator.iter_errors(data), key=lambda error: list(error.absolute_path))
    if errors:
        first = errors[0]
        location = ".".join(str(part) for part in first.absolute_path) or "<root>"
        raise RuleSchemaError(f"{path}: {location}: {first.message}")

    for rule in data.get("rules", []):
        unknown = set(rule.get("check", {})) - SUPPORTED_PRIMITIVES
        if unknown:
            raise RuleSchemaError(f"{path}: unsupported check primitive: {sorted(unknown)[0]}")
        _validate_reason_template(str(rule["reason_template"]), path)
