"""Real FastMCP protocol tests for D1 MCP graph tools (`kb_graph_resolve`, `kb_graph_traverse`)."""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import pytest

fastmcp_mod = pytest.importorskip("mcp.server.fastmcp")
from mcp import types as mcp_types  # noqa: E402
from mcp.server.fastmcp.exceptions import ToolError  # noqa: E402

from octopus_kb_compound.cli import main as cli_main  # noqa: E402
from octopus_kb_mcp.server import mcp as server_mcp  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
DOMAIN_VAULT = REPO_ROOT / "eval" / "corpora" / "domain-vault"
EXAMPLE_V2 = REPO_ROOT / "examples" / "domain-schemas" / "pump-service-v2.yaml"


def _dispatch_call_tool(name: str, arguments: dict) -> mcp_types.CallToolResult:
    handler = server_mcp._mcp_server.request_handlers[mcp_types.CallToolRequest]
    req = mcp_types.CallToolRequest(
        params=mcp_types.CallToolRequestParams(name=name, arguments=arguments)
    )
    server_result = asyncio.run(handler(req))
    assert isinstance(server_result.root, mcp_types.CallToolResult)
    return server_result.root


def _extract_payload(result: mcp_types.CallToolResult) -> dict:
    if result.structuredContent is not None:
        return result.structuredContent
    return json.loads(result.content[0].text)


def _assert_bounded_error(result: mcp_types.CallToolResult, forbidden: str = "MARKER") -> str:
    assert result.isError is True
    assert result.content
    text = result.content[0].text
    assert text
    assert "\n" not in text and "\r" not in text
    assert len(text) <= 240
    if forbidden:
        assert forbidden not in text
    return text


def _make_v2_vault(dest: Path) -> Path:
    shutil.copytree(DOMAIN_VAULT, dest)
    shutil.copy2(EXAMPLE_V2, dest / ".octopus-kb" / "domain-schema.yaml")
    return dest


def test_fastmcp_graph_tools_match_cli_json_for_success_empty_and_ambiguous(
    tmp_path: Path, capsys
):
    vault = _make_v2_vault(tmp_path / "v2")

    # 1. kb_graph_resolve: success, not_found, ambiguous (duplicate_entity_id)
    for query, scope in (
        ("FC-101", "PX100"),
        ("NONEXISTENT-999", None),
        ("SP-307", None),
    ):
        argv = ["graph", "resolve", query, "--vault", str(vault), "--json"]
        if scope is not None:
            argv.extend(["--scope", scope])
        cli_main(argv)
        cli_payload = json.loads(capsys.readouterr().out)

        args = {"vault": str(vault), "query": query}
        if scope is not None:
            args["scope"] = scope
        res = _dispatch_call_tool("kb_graph_resolve", args)
        assert res.isError is False
        assert _extract_payload(res) == cli_payload

    # 2. kb_graph_traverse: success, not_found, ambiguous
    for start, max_hops, rel_types in (
        ("RG-201", 3, ["sub_guide"]),
        ("NONEXISTENT-999", 2, None),
        ("SP-307", 2, None),
    ):
        argv = ["graph", "traverse", start, "--vault", str(vault), "--max-hops", str(max_hops), "--json"]
        for rt in rel_types or []:
            argv.extend(["--relation-type", rt])
        cli_main(argv)
        cli_payload = json.loads(capsys.readouterr().out)

        args = {"vault": str(vault), "start": start, "max_hops": max_hops}
        if rel_types is not None:
            args["relation_types"] = rel_types
        res = _dispatch_call_tool("kb_graph_traverse", args)
        assert res.isError is False
        assert _extract_payload(res) == cli_payload


def test_fastmcp_graph_tools_strict_validation_literal_strings_bounds_and_recovery(
    tmp_path: Path,
):
    vault = _make_v2_vault(tmp_path / "v2")

    # 1. Literal scope "null" and "[]" MUST be preserved as strings (NOT coerced to None or [])!
    for literal in ("null", "[]"):
        res = _dispatch_call_tool(
            "kb_graph_resolve",
            {"vault": str(vault), "query": "FC-101", "scope": literal},
        )
        assert res.isError is False
        payload = _extract_payload(res)
        assert payload["scope"] == literal
        assert payload["canonical_scope"] == literal
        # FC-101 only applies to PX-100, so literal scope "null"/"[]" excludes it as scope_mismatch!
        assert payload["status"] == "not_found"
        assert payload["excluded_counts"]["scope_mismatch"] == 1

    # 2. max_hops coercion rejections: true, 2.0, "2", "MARKER", 0, 6, None
    for bad_hops in (True, 2.0, "2", "MARKER", 0, 6, None):
        res = _dispatch_call_tool(
            "kb_graph_traverse",
            {"vault": str(vault), "start": "RG-201", "max_hops": bad_hops},
        )
        _assert_bounded_error(res, forbidden="MARKER")

    # 3. relation_types rejections: encoded JSON string '["x"]' and list of dicts [{"MARKER": 3}]
    #    and exact 50 items OK vs 51 items rejected, 500-char item OK (fails undeclared cleanly) vs 501-char rejected
    res_50 = _dispatch_call_tool(
        "kb_graph_traverse",
        {"vault": str(vault), "start": "RG-201", "relation_types": ["sub_guide"] * 50},
    )
    assert res_50.isError is False
    for bad_rels in ('["sub_guide"]', [{"MARKER": 3}], ["sub_guide"] * 51, ["MARKER" + ("x" * 495)]):
        res = _dispatch_call_tool(
            "kb_graph_traverse",
            {"vault": str(vault), "start": "RG-201", "relation_types": bad_rels},
        )
        _assert_bounded_error(res, forbidden="MARKER")

    # 4. String length bounds: 500 chars OK, 501 chars rejected
    res_500 = _dispatch_call_tool(
        "kb_graph_resolve",
        {"vault": str(vault), "query": "Q" * 500},
    )
    assert res_500.isError is False
    res_501 = _dispatch_call_tool(
        "kb_graph_resolve",
        {"vault": str(vault), "query": "MARKER" + ("Q" * 495)},
    )
    _assert_bounded_error(res_501, forbidden="MARKER")

    # 5. Missing required args and unknown args (no MARKER echo!)
    for tool_name, bad_args in (
        ("kb_graph_resolve", {"vault": str(vault)}),
        ("kb_graph_resolve", {"query": "FC-101"}),
        ("kb_graph_resolve", {"vault": str(vault), "query": "FC-101", "MARKER_UNKNOWN": "MARKER_VAL"}),
        ("kb_graph_traverse", {"vault": str(vault)}),
        ("kb_graph_traverse", {"start": "RG-201"}),
        ("kb_graph_traverse", {"vault": str(vault), "start": "RG-201", "MARKER_EXTRA": 1}),
    ):
        res = _dispatch_call_tool(tool_name, bad_args)
        _assert_bounded_error(res, forbidden="MARKER")

    # 6. Whole argument mapping > 64 KiB rejected without echo
    huge_vault = str(vault) + ("/" + "MARKER" * 11000)
    res_huge = _dispatch_call_tool(
        "kb_graph_resolve",
        {"vault": huge_vault, "query": "FC-101"},
    )
    _assert_bounded_error(res_huge, forbidden="MARKER")

    # 7. Direct call_tool raises ToolError (never SystemExit)
    with pytest.raises(ToolError) as exc_info:
        asyncio.run(
            server_mcp.call_tool(
                "kb_graph_traverse",
                {"vault": str(vault), "start": "RG-201", "max_hops": "MARKER"},
            )
        )
    assert "\n" not in str(exc_info.value) and "MARKER" not in str(exc_info.value)

    # 8. Valid call immediately succeeds on the SAME server after all errors
    ok = _dispatch_call_tool("kb_graph_resolve", {"vault": str(vault), "query": "FC-101"})
    assert ok.isError is False
    assert _extract_payload(ok)["matched"]["entity_id"] == "FC-101"


def test_fastmcp_graph_tools_resolve_vault_mapping_per_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    vault_a = _make_v2_vault(tmp_path / "vault_a")
    vault_b = _make_v2_vault(tmp_path / "vault_b")
    # Customize vault_b so we can tell which vault answered!
    (vault_b / "wiki" / "specs" / "sp-only-b.md").write_text(
        "---\n"
        'title: "Only In Vault B"\n'
        "type: entity\nlang: en\nrole: entity\nlayer: wiki\n"
        'summary: "Unique to vault B."\n'
        "tags: []\n"
        "entity_type: spec_sheet\n"
        "entity_id: SP-ONLY-B\n"
        "---\n",
        encoding="utf-8",
    )

    # Request 1: allow only vault_a -> vault_a succeeds, vault_b rejected (outside_root)
    monkeypatch.setenv(
        "OCTOPUS_KB_VAULTS",
        json.dumps({"va": {"root": str(vault_a), "allowed_access_labels": ["internal"]}}),
    )
    res_a_ok = _dispatch_call_tool("kb_graph_resolve", {"vault": str(vault_a), "query": "SP-ONLY-B"})
    assert res_a_ok.isError is False
    assert _extract_payload(res_a_ok)["status"] == "not_found"

    res_b_denied = _dispatch_call_tool("kb_graph_resolve", {"vault": str(vault_b), "query": "SP-ONLY-B"})
    err_b = _assert_bounded_error(res_b_denied, forbidden=str(vault_b))
    assert "outside_root" in err_b

    # Change vault mapping between requests on the SAME server -> now only vault_b is allowed!
    monkeypatch.setenv(
        "OCTOPUS_KB_VAULTS",
        json.dumps({"vb": {"root": str(vault_b), "allowed_access_labels": ["internal"]}}),
    )
    res_a_denied = _dispatch_call_tool("kb_graph_resolve", {"vault": str(vault_a), "query": "SP-ONLY-B"})
    err_a = _assert_bounded_error(res_a_denied, forbidden=str(vault_a))
    assert "outside_root" in err_a

    res_b_ok = _dispatch_call_tool("kb_graph_resolve", {"vault": str(vault_b), "query": "SP-ONLY-B"})
    assert res_b_ok.isError is False
    assert _extract_payload(res_b_ok)["status"] == "matched"
    assert _extract_payload(res_b_ok)["matched"]["entity_id"] == "SP-ONLY-B"

    res_t_ok = _dispatch_call_tool("kb_graph_traverse", {"vault": str(vault_b), "start": "SP-ONLY-B"})
    assert res_t_ok.isError is False
    assert _extract_payload(res_t_ok)["status"] == "ok"
    assert _extract_payload(res_t_ok)["start_node"]["entity_id"] == "SP-ONLY-B"
