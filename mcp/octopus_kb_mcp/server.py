from __future__ import annotations

import json
from typing import Any
import unicodedata

from mcp.server.fastmcp import FastMCP

try:
    from mcp.server.fastmcp.exceptions import ToolError
except ModuleNotFoundError:  # pragma: no cover - test stub without submodules

    class ToolError(Exception):
        pass

from octopus_kb_compound.domain_index import DomainSchemaError
from octopus_kb_compound.graph_query import (
    GraphQueryError,
    MAX_TRAVERSE_HOPS,
    MIN_TRAVERSE_HOPS,
    VALID_TRAVERSE_DIRECTIONS,
)
from octopus_kb_compound.profile import ProfileError
from octopus_kb_compound.resolver import VaultRootError, require_mcp_mapping

from . import tools

_MAX_GRAPH_ARG_STR_CHARS = 500
_MAX_GRAPH_ARG_LIST_ITEMS = 50
_MAX_GRAPH_ARGS_BYTES = 64 * 1024
_MAX_TOOL_ERROR_CHARS = 240
_TESTED_MCP_VERSION_SPEC = "mcp>=1.0,<2 (verified on 1.30.0)"
_SAFE_VAULT_ERROR_REASONS = frozenset(
    {
        "vaults_unconfigured",
        "vault_unconfigured",
        "managed_root",
        "outside_root",
        "not_found",
        "outside_wiki",
        "symlink_in_path",
    }
)


def _bounded_tool_error(code: str, detail: str) -> ToolError:
    cleaned = "".join(
        ch
        if not (ch in ("\n", "\r", "\t") or unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp"))
        else " "
        for ch in f"{code}: {detail}"
    )
    collapsed = " ".join(cleaned.split())
    if len(collapsed) > _MAX_TOOL_ERROR_CHARS:
        collapsed = collapsed[: _MAX_TOOL_ERROR_CHARS - 3].rstrip() + "..."
    return ToolError(collapsed)


def _check_args_envelope(arguments: Any) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        raise _bounded_tool_error("invalid_arguments", "tool arguments must be a JSON object")
    try:
        encoded = json.dumps(
            arguments, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise _bounded_tool_error(
            "invalid_arguments", "tool arguments contain non-JSON or non-finite values"
        ) from None
    if len(encoded) > _MAX_GRAPH_ARGS_BYTES:
        raise _bounded_tool_error(
            "arguments_too_large",
            f"tool argument payload exceeds {_MAX_GRAPH_ARGS_BYTES} bytes",
        )
    return arguments


def _check_allowed_and_required_keys(
    args: dict[str, Any],
    *,
    required: frozenset[str],
    allowed: frozenset[str],
) -> None:
    for key in args:
        if not isinstance(key, str) or key not in allowed:
            raise _bounded_tool_error("unknown_argument", "unexpected argument provided")
    for req in sorted(required):
        if req not in args or args[req] is None:
            raise _bounded_tool_error("missing_argument", f"required argument '{req}' is missing")


def _require_json_str(value: Any, name: str, *, max_chars: int | None) -> str:
    if not isinstance(value, str):
        raise _bounded_tool_error("invalid_argument", f"argument '{name}' must be a JSON string")
    if max_chars is not None and len(value) > max_chars:
        raise _bounded_tool_error(
            "argument_too_long",
            f"argument '{name}' exceeds {max_chars} characters",
        )
    return value


def _optional_json_str(value: Any, name: str, *, max_chars: int = _MAX_GRAPH_ARG_STR_CHARS) -> str | None:
    if value is None:
        return None
    return _require_json_str(value, name, max_chars=max_chars)


def _optional_json_str_list(value: Any, name: str) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, list):
        raise _bounded_tool_error(
            "invalid_argument", f"argument '{name}' must be a JSON array of strings"
        )
    if len(value) > _MAX_GRAPH_ARG_LIST_ITEMS:
        raise _bounded_tool_error(
            "argument_too_long",
            f"argument '{name}' exceeds {_MAX_GRAPH_ARG_LIST_ITEMS} items",
        )
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise _bounded_tool_error(
                "invalid_argument", f"argument '{name}' must contain only JSON strings"
            )
        if len(item) > _MAX_GRAPH_ARG_STR_CHARS:
            raise _bounded_tool_error(
                "argument_too_long",
                f"argument '{name}' item exceeds {_MAX_GRAPH_ARG_STR_CHARS} characters",
            )
        out.append(item)
    return out


def _validate_graph_resolve_args(raw_args: Any) -> dict[str, Any]:
    args = _check_args_envelope(raw_args)
    _check_allowed_and_required_keys(
        args,
        required=frozenset({"vault", "query"}),
        allowed=frozenset({"vault", "query", "scope", "variant"}),
    )
    return {
        "vault": _require_json_str(args["vault"], "vault", max_chars=None),
        "query": _require_json_str(args["query"], "query", max_chars=_MAX_GRAPH_ARG_STR_CHARS),
        "scope": _optional_json_str(args.get("scope"), "scope"),
        "variant": _optional_json_str(args.get("variant"), "variant"),
    }


def _validate_graph_traverse_args(raw_args: Any) -> dict[str, Any]:
    args = _check_args_envelope(raw_args)
    _check_allowed_and_required_keys(
        args,
        required=frozenset({"vault", "start"}),
        allowed=frozenset({"vault", "start", "max_hops", "relation_types", "direction"}),
    )
    max_hops = 2
    if "max_hops" in args:
        raw_hops = args["max_hops"]
        if type(raw_hops) is not int:
            raise _bounded_tool_error(
                "invalid_argument", "argument 'max_hops' must be a JSON integer"
            )
        if raw_hops < MIN_TRAVERSE_HOPS or raw_hops > MAX_TRAVERSE_HOPS:
            raise _bounded_tool_error(
                "invalid_argument",
                f"argument 'max_hops' must be between {MIN_TRAVERSE_HOPS} and {MAX_TRAVERSE_HOPS}",
            )
        max_hops = raw_hops

    direction = "out"
    if "direction" in args:
        raw_dir = _require_json_str(args["direction"], "direction", max_chars=16)
        if raw_dir not in VALID_TRAVERSE_DIRECTIONS:
            raise _bounded_tool_error(
                "invalid_argument", "argument 'direction' must be 'out', 'in', or 'both'"
            )
        direction = raw_dir

    return {
        "vault": _require_json_str(args["vault"], "vault", max_chars=None),
        "start": _require_json_str(args["start"], "start", max_chars=_MAX_GRAPH_ARG_STR_CHARS),
        "max_hops": max_hops,
        "relation_types": _optional_json_str_list(args.get("relation_types"), "relation_types"),
        "direction": direction,
    }


def _validate_graph_step_tree_args(raw_args: Any) -> dict[str, Any]:
    args = _check_args_envelope(raw_args)
    _check_allowed_and_required_keys(
        args,
        required=frozenset({"vault", "tree"}),
        allowed=frozenset({"vault", "tree", "scope", "ruled_out", "confirmed"}),
    )
    return {
        "vault": _require_json_str(args["vault"], "vault", max_chars=None),
        "tree": _require_json_str(args["tree"], "tree", max_chars=_MAX_GRAPH_ARG_STR_CHARS),
        "scope": _optional_json_str(args.get("scope"), "scope"),
        "ruled_out": _optional_json_str_list(args.get("ruled_out"), "ruled_out"),
        "confirmed": _optional_json_str_list(args.get("confirmed"), "confirmed"),
    }


_GRAPH_TOOL_VALIDATORS = {
    "kb_graph_resolve": _validate_graph_resolve_args,
    "kb_graph_traverse": _validate_graph_traverse_args,
    "kb_graph_step_tree": _validate_graph_step_tree_args,
}


class _StrictGraphFastMCP(FastMCP):
    """FastMCP subclass that strictly validates raw arguments for graph tools before coercion."""

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        validator = _GRAPH_TOOL_VALIDATORS.get(name)
        if validator is None:
            return await super().call_tool(name, arguments)
        tool_manager = getattr(self, "_tool_manager", None)
        if tool_manager is None or not callable(getattr(tool_manager, "get_tool", None)):
            raise _bounded_tool_error(
                "adapter_incompatible",
                f"FastMCP tool manager hook unavailable ({_TESTED_MCP_VERSION_SPEC})",
            )
        tool = tool_manager.get_tool(name)
        if tool is None:
            raise _bounded_tool_error("unknown_tool", "unknown graph tool")
        fn_meta = getattr(tool, "fn_metadata", None)
        if fn_meta is None or not callable(getattr(fn_meta, "convert_result", None)):
            raise _bounded_tool_error(
                "adapter_incompatible",
                f"FastMCP result converter hook unavailable ({_TESTED_MCP_VERSION_SPEC})",
            )
        validated = validator(arguments)
        try:
            result = tool.fn(**validated)
        except ToolError:
            raise
        except (DomainSchemaError, GraphQueryError) as exc:
            raise _bounded_tool_error("graph_tool_error", str(exc)) from None
        except ProfileError:
            # Never forward ProfileError text: YAML parse diagnostics may include vault profile excerpts.
            raise _bounded_tool_error("profile_error", "invalid vault profile configuration") from None
        except VaultRootError as exc:
            safe_reason = (
                exc.reason if exc.reason in _SAFE_VAULT_ERROR_REASONS else "invalid_vault"
            )
            raise _bounded_tool_error("vault_error", safe_reason) from None
        except Exception:
            raise _bounded_tool_error("graph_tool_error", f"failed executing {name}") from None
        return fn_meta.convert_result(result)


def verify_fastmcp_adapter_compat(server: FastMCP | None = None) -> None:
    """Verify the FastMCP private hooks relied upon by the strict graph-tool adapter."""
    target = mcp if server is None else server
    tool_manager = getattr(target, "_tool_manager", None)
    if tool_manager is None or not callable(getattr(tool_manager, "get_tool", None)):
        raise RuntimeError(
            "Incompatible FastMCP SDK: missing '_tool_manager.get_tool' required by "
            f"graph tool dispatch adapter (tested with {_TESTED_MCP_VERSION_SPEC})"
        )
    for tool_name in sorted(_GRAPH_TOOL_VALIDATORS):
        tool = tool_manager.get_tool(tool_name)
        if tool is None or not callable(getattr(tool, "fn", None)):
            raise RuntimeError(
                f"Incompatible FastMCP SDK: graph tool '{tool_name}' is not accessible "
                f"via '_tool_manager.get_tool' (tested with {_TESTED_MCP_VERSION_SPEC})"
            )
        fn_meta = getattr(tool, "fn_metadata", None)
        if fn_meta is None or not callable(getattr(fn_meta, "convert_result", None)):
            raise RuntimeError(
                f"Incompatible FastMCP SDK: missing 'fn_metadata.convert_result' on "
                f"'{tool_name}' (tested with {_TESTED_MCP_VERSION_SPEC})"
            )


mcp = _StrictGraphFastMCP("octopus-kb")


@mcp.tool()
def kb_export_graph(vault: str) -> dict:
    return tools.export_graph(vault)


@mcp.tool()
def kb_export_wiki(vault: str, out_dir: str) -> dict:
    return tools.export_wiki(vault, out_dir)


@mcp.tool()
def kb_retrieve_bundle(vault: str, query: str, max_tokens: int = 1500, max_text_chars: int = 4000) -> dict:
    return tools.retrieve_bundle(vault, query, max_tokens=max_tokens, max_text_chars=max_text_chars)


@mcp.tool()
def kb_ingest(vault: str, markdown: str, title: str | None = None, tags: list[str] | None = None) -> dict:
    return tools.ingest(vault, markdown, title=title, tags=tags or [])


@mcp.tool()
def kb_ingest_envelope(
    vault_id: str,
    manifest: dict,
    parts: list[dict],
    approval: dict | None = None,
    attestation: dict | None = None,
) -> dict:
    return tools.ingest_envelope(vault_id, manifest, parts, approval, attestation)


@mcp.tool()
def kb_neighbors(vault: str, page: str) -> dict:
    return tools.neighbors(vault, page)


@mcp.tool()
def kb_lookup(vault: str, term: str) -> dict:
    return tools.lookup(vault, term)


@mcp.tool()
def kb_propose(vault: str, raw_path: str, profile: str | dict | None = None) -> dict:
    return tools.propose(vault, raw_path, profile=profile)


@mcp.tool()
def kb_validate(
    vault: str,
    proposal_path: str,
    apply: bool = False,
    approval: dict | None = None,
) -> dict:
    return tools.validate(vault, proposal_path, apply=apply, approval=approval)


@mcp.tool()
def kb_graph_resolve(
    vault: str,
    query: str,
    scope: str | None = None,
    variant: str | None = None,
) -> dict:
    return tools.graph_resolve(vault, query, scope=scope, variant=variant)


@mcp.tool()
def kb_graph_traverse(
    vault: str,
    start: str,
    max_hops: int = 2,
    relation_types: list[str] | None = None,
    direction: str = "out",
) -> dict:
    return tools.graph_traverse(
        vault,
        start,
        max_hops=max_hops,
        relation_types=relation_types,
        direction=direction,
    )


@mcp.tool()
def kb_graph_step_tree(
    vault: str,
    tree: str,
    scope: str | None = None,
    ruled_out: list[str] | None = None,
    confirmed: list[str] | None = None,
) -> dict:
    return tools.graph_step_tree(
        vault,
        tree,
        scope=scope,
        ruled_out=ruled_out,
        confirmed=confirmed,
    )


def main() -> None:
    require_mcp_mapping()
    verify_fastmcp_adapter_compat(mcp)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
