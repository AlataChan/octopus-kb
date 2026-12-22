"""Server-level FastMCP tests for domain-schema error recovery (§3.1.3 & §4.5 item 2a)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

fastmcp_mod = pytest.importorskip("mcp.server.fastmcp")
from mcp import types as mcp_types  # noqa: E402
from mcp.server.fastmcp.exceptions import ToolError  # noqa: E402

from octopus_kb_mcp.server import mcp as server_mcp  # noqa: E402

VALID_SCHEMA = """\
version: 1
domain: pump_service

entity_types:
  fault_code:
    required_fields: [applies_to]
  repair_guide:
    required_fields: [component, fault_mode]
    field_types: { fault_mode: str }

relation_types:
  maps_to: { from: [fault_code], to: [repair_guide], dangling: error }
"""


def _make_valid_vault(root: Path) -> Path:
    (root / "wiki").mkdir(parents=True)
    (root / ".octopus-kb").mkdir(parents=True)
    (root / ".octopus-kb" / "domain-schema.yaml").write_text(VALID_SCHEMA, encoding="utf-8")
    (root / "wiki" / "fc1.md").write_text(
        "---\n"
        'title: "Fault 101"\n'
        "type: concept\n"
        "lang: en\n"
        "role: concept\n"
        "layer: wiki\n"
        'summary: "Fault 101."\n'
        "tags: []\n"
        "entity_type: fault_code\n"
        "entity_id: FC-101\n"
        "applies_to: [PX-100]\n"
        "relations:\n"
        "  - type: maps_to\n"
        "    target: RG-101\n"
        "---\n",
        encoding="utf-8",
    )
    (root / "wiki" / "rg1.md").write_text(
        "---\n"
        'title: "Seal Guide"\n'
        "type: concept\n"
        "lang: en\n"
        "role: concept\n"
        "layer: wiki\n"
        'summary: "Seal guide."\n'
        "tags: []\n"
        "entity_type: repair_guide\n"
        "entity_id: RG-101\n"
        "component: seal\n"
        "fault_mode: leak\n"
        "---\n",
        encoding="utf-8",
    )
    return root


def _make_broken_vault(root: Path, secret: str) -> Path:
    (root / "wiki").mkdir(parents=True)
    (root / ".octopus-kb").mkdir(parents=True)
    (root / ".octopus-kb" / "domain-schema.yaml").write_text(
        f"version: 3\ndomain: {secret}\nentity_types: {{}}\n",
        encoding="utf-8",
    )
    (root / "wiki" / "page.md").write_text(
        '---\ntitle: "Page"\ntype: note\nlang: en\nrole: note\nlayer: wiki\nsummary: "P."\ntags: []\n---\n',
        encoding="utf-8",
    )
    return root


def _dispatch_call_tool(name: str, arguments: dict) -> mcp_types.CallToolResult:
    handler = server_mcp._mcp_server.request_handlers[mcp_types.CallToolRequest]
    req = mcp_types.CallToolRequest(
        params=mcp_types.CallToolRequestParams(name=name, arguments=arguments)
    )
    server_result = asyncio.run(handler(req))
    assert isinstance(server_result.root, mcp_types.CallToolResult)
    return server_result.root


def _extract_payload(result) -> dict:
    if isinstance(result, mcp_types.CallToolResult):
        if result.structuredContent is not None:
            return result.structuredContent
        return json.loads(result.content[0].text)
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], dict):
        return result[1]
    if isinstance(result, dict):
        return result
    return json.loads(result[0].text)


def test_fastmcp_server_returns_tool_error_on_bad_schema_then_serves_valid_request(tmp_path: Path):
    secret = "SECRET_MCP_SERVER_DO_NOT_ECHO"
    bad_vault = _make_broken_vault(tmp_path / "bad", secret)
    good_vault = _make_valid_vault(tmp_path / "good")

    # 1. Protocol-level CallToolRequest handler: bad schema -> isError=True, bounded one-line error, no secret
    err_graph = _dispatch_call_tool("kb_export_graph", {"vault": str(bad_vault)})
    assert err_graph.isError is True
    assert err_graph.content
    err_text = err_graph.content[0].text
    assert err_text and "\n" not in err_text and len(err_text) <= 300
    assert secret not in err_text

    # Immediately following valid request on the SAME server succeeds
    ok_graph = _dispatch_call_tool("kb_export_graph", {"vault": str(good_vault)})
    assert ok_graph.isError is False
    graph_data = _extract_payload(ok_graph)
    assert any(edge["relation_type"] == "maps_to" for edge in graph_data["edges"])

    # Same sequence for kb_neighbors
    err_nb = _dispatch_call_tool(
        "kb_neighbors", {"vault": str(bad_vault), "page": "wiki/page.md"}
    )
    assert err_nb.isError is True
    err_nb_text = err_nb.content[0].text
    assert err_nb_text and "\n" not in err_nb_text and len(err_nb_text) <= 300
    assert secret not in err_nb_text

    ok_nb = _dispatch_call_tool(
        "kb_neighbors", {"vault": str(good_vault), "page": "wiki/rg1.md"}
    )
    assert ok_nb.isError is False
    nb_data = _extract_payload(ok_nb)
    assert any(
        row["via"] == "relation" and row["relation_type"] == "maps_to" and row["count"] == 1
        for row in nb_data["inbound"]
    )

    # 2. Direct FastMCP.call_tool raises ToolError (never SystemExit), then serves next call cleanly
    with pytest.raises(ToolError) as exc_info:
        asyncio.run(server_mcp.call_tool("kb_export_graph", {"vault": str(bad_vault)}))
    msg = str(exc_info.value)
    assert "\n" not in msg and len(msg) <= 300 and secret not in msg

    direct_res = asyncio.run(
        server_mcp.call_tool("kb_export_graph", {"vault": str(good_vault)})
    )
    direct_data = _extract_payload(direct_res)
    assert any(edge["relation_type"] == "maps_to" for edge in direct_data["edges"])
