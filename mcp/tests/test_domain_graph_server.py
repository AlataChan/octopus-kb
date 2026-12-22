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
TREE_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "domain_p2" / "pump_fault_tree.md"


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
    tree_dir = dest / "wiki" / "trees"
    tree_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(TREE_FIXTURE, tree_dir / "pump-vibration.md")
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

    # 3. kb_graph_step_tree: success, zero remaining paths, not_found, ambiguous
    for tree, scope, ruled_out, confirmed in (
        ("FT-501", "PX100", ["R1"], None),
        ("FT-501", "PX-100", ["R1", "R3"], ["Bearing Wear"]),
        ("NO-SUCH-TREE", None, None, None),
        ("SP-307", None, None, None),
    ):
        argv = ["graph", "step-tree", tree, "--vault", str(vault), "--json"]
        if scope is not None:
            argv.extend(["--scope", scope])
        for r in ruled_out or []:
            argv.extend(["--ruled-out", r])
        for c in confirmed or []:
            argv.extend(["--confirmed", c])
        cli_main(argv)
        cli_payload = json.loads(capsys.readouterr().out)

        args: dict = {"vault": str(vault), "tree": tree}
        if scope is not None:
            args["scope"] = scope
        if ruled_out is not None:
            args["ruled_out"] = ruled_out
        if confirmed is not None:
            args["confirmed"] = confirmed
        res = _dispatch_call_tool("kb_graph_step_tree", args)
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

        res_st = _dispatch_call_tool(
            "kb_graph_step_tree",
            {"vault": str(vault), "tree": "FT-501", "scope": literal},
        )
        assert res_st.isError is False
        st_payload = _extract_payload(res_st)
        assert st_payload["scope"] == literal
        assert st_payload["canonical_scope"] == literal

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
        ("kb_graph_step_tree", {"vault": str(vault)}),
        ("kb_graph_step_tree", {"tree": "FT-501"}),
        ("kb_graph_step_tree", {"vault": str(vault), "tree": "FT-501", "MARKER_EXTRA": 1}),
        ("kb_graph_step_tree", {"vault": str(vault), "tree": "FT-501", "ruled_out": '["R1"]'}),
        ("kb_graph_step_tree", {"vault": str(vault), "tree": "FT-501", "confirmed": [{"MARKER": 3}]}),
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

    res_st_ok = _dispatch_call_tool("kb_graph_step_tree", {"vault": str(vault_b), "tree": "FT-501"})
    assert res_st_ok.isError is False
    assert _extract_payload(res_st_ok)["remaining_paths"] == 6


def test_fastmcp_graph_tools_redact_malformed_profile_and_recover(tmp_path: Path):
    """Review B1 regression: malformed .octopus-kb.yml containing MARKER never leaks into MCP errors."""
    bad_dup = _make_v2_vault(tmp_path / "bad_profile_dup")
    (bad_dup / ".octopus-kb.yml").write_text(
        "MARKER_PROFILE_SECRET: first\nMARKER_PROFILE_SECRET: second\n",
        encoding="utf-8",
    )
    bad_syntax = _make_v2_vault(tmp_path / "bad_profile_syntax")
    (bad_syntax / ".octopus-kb.yml").write_text(
        "exclude_globs:\n  - *MARKER_PROFILE_SECRET\n",
        encoding="utf-8",
    )
    good_vault = _make_v2_vault(tmp_path / "good_vault")

    for bad_vault in (bad_dup, bad_syntax):
        res_r = _dispatch_call_tool(
            "kb_graph_resolve", {"vault": str(bad_vault), "query": "FC-101"}
        )
        err_r = _assert_bounded_error(res_r, forbidden="MARKER_PROFILE_SECRET")
        assert "profile_error" in err_r

        res_t = _dispatch_call_tool(
            "kb_graph_traverse", {"vault": str(bad_vault), "start": "RG-201"}
        )
        err_t = _assert_bounded_error(res_t, forbidden="MARKER_PROFILE_SECRET")
        assert "profile_error" in err_t

    # Valid request on the SAME server succeeds immediately afterwards
    ok = _dispatch_call_tool("kb_graph_resolve", {"vault": str(good_vault), "query": "FC-101"})
    assert ok.isError is False
    assert _extract_payload(ok)["matched"]["entity_id"] == "FC-101"


def test_fastmcp_graph_tools_handle_surrogate_titles_without_crash(tmp_path: Path):
    """Review B2 regression: real FastMCP calls succeed when page titles contain lone surrogates."""
    vault = tmp_path / "mcp_surr"
    (vault / "wiki").mkdir(parents=True)
    (vault / ".octopus-kb").mkdir(parents=True)
    (vault / ".octopus-kb" / "domain-schema.yaml").write_text(
        "version: 2\ndomain: demo\nentity_types:\n  node: {}\n"
        "relation_types:\n  link: { from: [node], to: [node] }\n",
        encoding="utf-8",
    )
    (vault / "wiki" / "s1.md").write_text(
        '---\ntitle: "Bad \\ud800"\nentity_type: node\nentity_id: S1\naliases: ["DupSurr"]\n'
        "relations:\n  - type: link\n    target: S2\n---\n",
        encoding="utf-8",
    )
    (vault / "wiki" / "s2.md").write_text(
        '---\ntitle: "Bad \\ud801"\nentity_type: node\nentity_id: S2\naliases: ["DupSurr"]\n---\n',
        encoding="utf-8",
    )

    res_m = _dispatch_call_tool("kb_graph_resolve", {"vault": str(vault), "query": "S1"})
    assert res_m.isError is False
    assert _extract_payload(res_m)["matched"]["title"] == "wiki/s1.md"

    res_a = _dispatch_call_tool("kb_graph_resolve", {"vault": str(vault), "query": "DupSurr"})
    assert res_a.isError is False
    assert [i["title"] for i in _extract_payload(res_a)["ambiguous"]["items"]] == [
        "wiki/s1.md",
        "wiki/s2.md",
    ]

    res_t = _dispatch_call_tool("kb_graph_traverse", {"vault": str(vault), "start": "S1"})
    assert res_t.isError is False
    pt = _extract_payload(res_t)
    assert pt["start_node"]["title"] == "wiki/s1.md"
    assert [n["title"] for n in pt["nodes"]["items"]] == ["wiki/s1.md", "wiki/s2.md"]


def test_fastmcp_graph_tools_exact_65536_mapping_and_500_char_item_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Review N3 regression: exact 65,536/65,537 byte envelope and 500/501 list-item boundaries."""
    from octopus_kb_compound import graph_query as gq_mod
    from octopus_kb_mcp import tools as mcp_tools_mod

    vault = _make_v2_vault(tmp_path / "v2_bounds")

    # 1. Exact 500-char relation_types item passes arg validation and reaches undeclared_relation_type;
    #    501-char item is rejected by argument_too_long (distinguishable error code & no MARKER echo).
    res_item_500 = _dispatch_call_tool(
        "kb_graph_traverse",
        {"vault": str(vault), "start": "RG-201", "relation_types": ["a" * 500]},
    )
    err_500 = _assert_bounded_error(res_item_500)
    assert "undeclared_relation_type" in err_500
    assert "argument_too_long" not in err_500

    res_item_501 = _dispatch_call_tool(
        "kb_graph_traverse",
        {"vault": str(vault), "start": "RG-201", "relation_types": ["MARKER" + ("a" * 495)]},
    )
    err_501 = _assert_bounded_error(res_item_501, forbidden="MARKER")
    assert "argument_too_long" in err_501
    assert "undeclared_relation_type" not in err_501

    # 2. Exact 65,536-byte argument mapping accepted (isError=False) vs 65,537-byte rejected (arguments_too_large).
    base_args = {"vault": "", "query": "FC-101"}
    overhead = len(
        json.dumps(base_args, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    )
    vault_token_65536 = "v" * (65_536 - overhead)
    args_65536 = {"vault": vault_token_65536, "query": "FC-101"}
    assert (
        len(
            json.dumps(args_65536, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        )
        == 65_536
    )
    vault_token_65537 = "MARKER" + ("v" * (65_537 - overhead - 6))
    args_65537 = {"vault": vault_token_65537, "query": "FC-101"}
    assert (
        len(
            json.dumps(args_65537, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        )
        == 65_537
    )

    real_resolve_vault = mcp_tools_mod.resolve_vault

    def _mapped_resolve_vault(v):
        if v == vault_token_65536:
            return vault.resolve()
        return real_resolve_vault(v)

    monkeypatch.setattr(mcp_tools_mod, "resolve_vault", _mapped_resolve_vault)
    monkeypatch.setattr(gq_mod, "resolve_vault", _mapped_resolve_vault)

    ok_65536 = _dispatch_call_tool("kb_graph_resolve", args_65536)
    assert ok_65536.isError is False
    assert _extract_payload(ok_65536)["matched"]["entity_id"] == "FC-101"

    err_65537 = _dispatch_call_tool("kb_graph_resolve", args_65537)
    err_65537_text = _assert_bounded_error(err_65537, forbidden="MARKER")
    assert "arguments_too_large" in err_65537_text


def test_fastmcp_adapter_compat_self_check_passes_and_fails_clearly_when_hooks_missing():
    """Review N4 regression: startup/self-check detects missing FastMCP private hooks with a clear message."""
    from types import SimpleNamespace
    from octopus_kb_mcp.server import verify_fastmcp_adapter_compat

    # Real installed server passes cleanly
    verify_fastmcp_adapter_compat(server_mcp)

    # Missing _tool_manager fails with clear RuntimeError
    with pytest.raises(RuntimeError, match="_tool_manager"):
        verify_fastmcp_adapter_compat(SimpleNamespace())  # type: ignore[arg-type]

    # Missing fn_metadata.convert_result fails with clear RuntimeError
    fake_tm = SimpleNamespace(
        get_tool=lambda name: SimpleNamespace(fn=lambda **kw: {}, fn_metadata=SimpleNamespace())
    )
    with pytest.raises(RuntimeError, match="fn_metadata.convert_result"):
        verify_fastmcp_adapter_compat(SimpleNamespace(_tool_manager=fake_tm))  # type: ignore[arg-type]


def test_fastmcp_export_wiki_honors_materialize_config_and_reports_errors(tmp_path: Path):
    vault = _make_v2_vault(tmp_path / "v2_mat")
    (vault / ".octopus-kb" / "config.toml").write_text(
        'version = 1\n[export]\nmaterialize = "header"\n',
        encoding="utf-8",
    )
    out_dir = tmp_path / "mcp_mat_out"
    res = _dispatch_call_tool(
        "kb_export_wiki", {"vault": str(vault), "out_dir": str(out_dir)}
    )
    assert res.isError is False
    fc_text = (out_dir / "wiki" / "fault-codes" / "fc-101-seal-leakage.md").read_text(encoding="utf-8")
    assert "> entity_type: fault\\_code\n> entity_id: FC-101\n" in fc_text

    # Missing schema with materialize="header" -> FastMCP tool error, no out_dir created
    no_schema_vault = tmp_path / "no_schema_mat"
    (no_schema_vault / "wiki").mkdir(parents=True)
    (no_schema_vault / ".octopus-kb").mkdir(parents=True)
    (no_schema_vault / ".octopus-kb" / "config.toml").write_text(
        'version = 1\n[export]\nmaterialize = "header"\n',
        encoding="utf-8",
    )
    (no_schema_vault / "wiki" / "p.md").write_text("---\ntitle: P\n---\nBody\n", encoding="utf-8")
    bad_out = tmp_path / "should_not_create"
    err = _dispatch_call_tool(
        "kb_export_wiki", {"vault": str(no_schema_vault), "out_dir": str(bad_out)}
    )
    assert err.isError is True
    assert not bad_out.exists()


def test_fastmcp_step_tree_redacts_duplicate_row_id_and_ignores_indented_code_tree(tmp_path: Path):
    """Review B4 & B5 MCP regressions: duplicate row ID never echoed; indented code block not a tree."""
    vault = _make_v2_vault(tmp_path / "v2_tree_sec")

    # B4: duplicate row id containing MARKER must never appear in FastMCP error
    secret_id = "MARKER_DUP_TREE_ROW_ID"
    (vault / "wiki" / "trees" / "dup-id-tree.md").write_text(
        "---\n"
        'title: "Dup ID Tree"\n'
        "type: entity\nlang: en\nrole: entity\nlayer: wiki\n"
        'summary: "Malformed duplicate row id."\n'
        "tags: []\n"
        "entity_type: fault_tree\n"
        "entity_id: FT-DUP-ROW\n"
        "---\n"
        "<!-- octopus:tree -->\n"
        "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
        "|---|---|---|---|---|---|---|\n"
        f"| {secret_id} | Seal | Wear |  | 1 mm | hot | PX-100 |\n"
        f"| {secret_id} | Shaft | Bend |  | 2 mm | hot | PX-100 |\n",
        encoding="utf-8",
    )
    err_dup = _dispatch_call_tool(
        "kb_graph_step_tree", {"vault": str(vault), "tree": "FT-DUP-ROW"}
    )
    err_text = _assert_bounded_error(err_dup, forbidden=secret_id)
    assert "row 2" in err_text and "row 1" in err_text

    # B5: 4-space indented example tree must NOT be executable via kb_graph_step_tree
    (vault / "wiki" / "trees" / "indented-example.md").write_text(
        "---\n"
        'title: "Indented Example Tree"\n'
        "type: entity\nlang: en\nrole: entity\nlayer: wiki\n"
        'summary: "Contains only an indented code block."\n'
        "tags: []\n"
        "entity_type: fault_tree\n"
        "entity_id: FT-INDENTED\n"
        "---\n"
        "Example:\n\n"
        "    <!-- octopus:tree -->\n"
        "    | ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
        "    |---|---|---|---|---|---|---|\n"
        "    | EX1 | Seal | Wear |  | 1 mm | hot | PX-100 |\n",
        encoding="utf-8",
    )
    err_ind = _dispatch_call_tool(
        "kb_graph_step_tree", {"vault": str(vault), "tree": "FT-INDENTED"}
    )
    _assert_bounded_error(err_ind)

    # B7: fenced code blocks opened on bullet/ordered list lines must NOT become executable trees
    fenced_rows = [
        "<!-- octopus:tree -->",
        "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |",
        "|---|---|---|---|---|---|---|",
        "| R1 | Seal | Wear |  | 1 mm | hot | PX-100 |",
        "| R2 | Bearing | Play |  | 0.2 mm | cold | PX-200 |",
    ]
    b7_examples = [
        (
            "FT-LIST-BULLET-TILDE",
            "list-bullet-tilde.md",
            "- ~~~markdown\n" + "\n".join(f"  {ln}" for ln in fenced_rows) + "\n  ~~~\n",
        ),
        (
            "FT-LIST-ORDERED-TILDE",
            "list-ordered-tilde.md",
            "1. ~~~markdown\n" + "\n".join(f"   {ln}" for ln in fenced_rows) + "\n   ~~~\n",
        ),
        (
            "FT-LIST-BULLET-BACKTICK4",
            "list-bullet-backtick4.md",
            "- ```` \n" + "\n".join(f"  {ln}" for ln in fenced_rows) + "\n  ````\n",
        ),
    ]
    for eid, fname, body in b7_examples:
        (vault / "wiki" / "trees" / fname).write_text(
            "---\n"
            f'title: "List Fenced {eid}"\n'
            "type: entity\nlang: en\nrole: entity\nlayer: wiki\n"
            'summary: "Fenced example inside list item."\n'
            "tags: []\n"
            "entity_type: fault_tree\n"
            f"entity_id: {eid}\n"
            "---\n"
            + body,
            encoding="utf-8",
        )
        err_list = _dispatch_call_tool("kb_graph_step_tree", {"vault": str(vault), "tree": eid})
        err_list_text = _assert_bounded_error(err_list, forbidden="R1")
        assert "R2" not in err_list_text

    # B7: list-fenced example preceding a real one-row tree returns ONLY the real tree
    real_tail = (
        "\n<!-- octopus:tree -->\n"
        "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope |\n"
        "|---|---|---|---|---|---|---|\n"
        "| ACTUAL | Real Cause | Check |  | <= 0.05 mm | run | PX-100 |\n"
    )
    for eid, fname, body in b7_examples:
        real_eid = f"{eid}-REAL"
        (vault / "wiki" / "trees" / f"real-{fname}").write_text(
            "---\n"
            f'title: "List Fenced Real {real_eid}"\n'
            "type: entity\nlang: en\nrole: entity\nlayer: wiki\n"
            'summary: "Fenced list example followed by real tree."\n'
            "tags: []\n"
            "entity_type: fault_tree\n"
            f"entity_id: {real_eid}\n"
            "---\n"
            + body
            + real_tail,
            encoding="utf-8",
        )
        ok_real = _dispatch_call_tool("kb_graph_step_tree", {"vault": str(vault), "tree": real_eid})
        assert ok_real.isError is False
        payload_real = _extract_payload(ok_real)
        assert payload_real["remaining_paths"] == 1
        assert [row["id"] for row in payload_real["rows"]["items"]] == ["ACTUAL"]

    # B10: ordered-list fence `2. ~~~markdown` after Setext heading and reference definition
    b10_six_rows = [
        "<!-- octopus:tree -->",
        "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope | Note |",
        "|---|---|---|---|---|---|---|---|",
        "| R1 | Seal | Face |  | 1 mm | hot | PX-100 | n1 |",
        "| R2 | Seal | Ring |  | 2 mm | hot | PX-200 | n2 |",
        "| R3 | Bearing | Race |  | 0.1 mm | cold |  | n3 |",
        "| R4 | Shaft | Bend |  | 0.2 mm | run | PX-200 | n4 |",
        "| R5 | Impeller | Wear |  | 0.5 mm | run | PX-100 | n5 |",
        "| R6 | Housing | Crack |  | none | run |  | n6 |",
    ]
    b10_fence = "2. ~~~markdown\n" + "\n".join(f"   {ln}" for ln in b10_six_rows) + "\n   ~~~\n"
    b10_real_tail = (
        "\n<!-- octopus:tree -->\n"
        "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope | Note |\n"
        "|---|---|---|---|---|---|---|---|\n"
        "| ACTUAL | Real Cause | Check |  | <= 0.05 mm | run | PX-100 | real |\n"
    )
    for label, prefix in (
        ("SETEXT", "Example\n===\n"),
        ("REFDEF", "[ref]: https://example.com\n"),
    ):
        alone_id = f"FT-B10-{label}-ALONE"
        comb_id = f"FT-B10-{label}-COMB"
        (vault / "wiki" / "trees" / f"b10-{label.lower()}-alone.md").write_text(
            "---\n"
            f'title: "B10 {label} Alone"\n'
            "type: entity\nlang: en\nrole: entity\nlayer: wiki\n"
            'summary: "B10 alone."\n'
            "tags: []\n"
            "entity_type: fault_tree\n"
            f"entity_id: {alone_id}\n"
            "---\n"
            + prefix
            + b10_fence,
            encoding="utf-8",
        )
        (vault / "wiki" / "trees" / f"b10-{label.lower()}-comb.md").write_text(
            "---\n"
            f'title: "B10 {label} Combined"\n'
            "type: entity\nlang: en\nrole: entity\nlayer: wiki\n"
            'summary: "B10 combined."\n'
            "tags: []\n"
            "entity_type: fault_tree\n"
            f"entity_id: {comb_id}\n"
            "---\n"
            + prefix
            + b10_fence
            + b10_real_tail,
            encoding="utf-8",
        )
        err_b10 = _dispatch_call_tool("kb_graph_step_tree", {"vault": str(vault), "tree": alone_id})
        _assert_bounded_error(err_b10, forbidden="R1")

        ok_b10 = _dispatch_call_tool("kb_graph_step_tree", {"vault": str(vault), "tree": comb_id})
        assert ok_b10.isError is False
        p_b10 = _extract_payload(ok_b10)
        assert p_b10["remaining_paths"] == 1
        assert [row["id"] for row in p_b10["rows"]["items"]] == ["ACTUAL"]

        ok_b10_px200 = _dispatch_call_tool(
            "kb_graph_step_tree", {"vault": str(vault), "tree": comb_id, "scope": "PX-200"}
        )
        assert ok_b10_px200.isError is False
        assert _extract_payload(ok_b10_px200)["remaining_paths"] == 0

    # B11: escaped backticks in adjacent cells keep 8 columns valid and reject malformed 9-column rows
    b11_hdr = (
        "<!-- octopus:tree -->\n"
        "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope | Note |\n"
        "|---|---|---|---|---|---|---|---|\n"
    )
    (vault / "wiki" / "trees" / "b11-8col.md").write_text(
        "---\n"
        'title: "B11 8-col"\n'
        "type: entity\nlang: en\nrole: entity\nlayer: wiki\n"
        'summary: "B11 8-col."\n'
        "tags: []\n"
        "entity_type: fault_tree\n"
        "entity_id: FT-B11-8COL\n"
        "---\n"
        + b11_hdr
        + "| R1 | Wear | Race |  | literal \\` | hot \\` run | PX-100 | note |\n",
        encoding="utf-8",
    )
    (vault / "wiki" / "trees" / "b11-9col.md").write_text(
        "---\n"
        'title: "B11 9-col"\n'
        "type: entity\nlang: en\nrole: entity\nlayer: wiki\n"
        'summary: "B11 9-col."\n'
        "tags: []\n"
        "entity_type: fault_tree\n"
        "entity_id: FT-B11-9COL\n"
        "---\n"
        + b11_hdr
        + "| R1 | Wear | Race |  | literal \\` | hot \\` run | PX-100 | PX-200 | note |\n",
        encoding="utf-8",
    )
    ok_b11_8 = _dispatch_call_tool(
        "kb_graph_step_tree", {"vault": str(vault), "tree": "FT-B11-8COL", "scope": "PX-100"}
    )
    assert ok_b11_8.isError is False
    assert _extract_payload(ok_b11_8)["remaining_paths"] == 1
    ok_b11_8_px200 = _dispatch_call_tool(
        "kb_graph_step_tree", {"vault": str(vault), "tree": "FT-B11-8COL", "scope": "PX-200"}
    )
    assert ok_b11_8_px200.isError is False
    assert _extract_payload(ok_b11_8_px200)["remaining_paths"] == 0

    for scope_arg in ({}, {"scope": "PX-100"}, {"scope": "PX-200"}):
        err_b11_9 = _dispatch_call_tool(
            "kb_graph_step_tree", {"vault": str(vault), "tree": "FT-B11-9COL", **scope_arg}
        )
        _assert_bounded_error(err_b11_9)

    # B12 (lazy list continuation) & B13 (list/blockquote/indented nested trees) under top-level-only contract
    b12_example = (
        "1. Read the sample\n"
        "before proceeding.\n"
        "2. ~~~markdown\n"
        + "\n".join(f"   {ln}" for ln in b10_six_rows)
        + "\n   ~~~\n"
    )
    b12_dup_example = b12_example.replace("| R2 |", "| R1 |")
    b13_nested = (
        "1. Diagnostics\n\n"
        "   <!-- octopus:tree -->\n\n"
        "   | ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope | Note |\n"
        "   |---|---|---|---|---|---|---|---|\n"
        "   | R1 | Wear | Race |  | 1 mm | hot | PX-100 | first |\n"
        "    | R2 | Wear | Race |  | 2 mm | hot | PX-200 | second |\n"
    )
    blockquote_nested = (
        "> <!-- octopus:tree -->\n"
        "> | ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope | Note |\n"
        "> |---|---|---|---|---|---|---|---|\n"
        "> | R1 | Wear | Race |  | 1 mm | hot | PX-100 | quoted |\n"
    )
    for eid, fname, body in (
        ("FT-B12-ALONE", "b12-alone.md", b12_example),
        ("FT-B12-DUP-ALONE", "b12-dup-alone.md", b12_dup_example),
        ("FT-B12-COMB", "b12-comb.md", b12_example + b10_real_tail),
        ("FT-B12-DUP-COMB", "b12-dup-comb.md", b12_dup_example + b10_real_tail),
        ("FT-B13-LIST", "b13-list.md", b13_nested),
        ("FT-QUOTE-TREE", "quote-tree.md", blockquote_nested),
    ):
        (vault / "wiki" / "trees" / fname).write_text(
            "---\n"
            f'title: "{eid}"\n'
            "type: entity\nlang: en\nrole: entity\nlayer: wiki\n"
            'summary: "Round 4 MCP regression."\n'
            "tags: []\n"
            "entity_type: fault_tree\n"
            f"entity_id: {eid}\n"
            "---\n"
            + body,
            encoding="utf-8",
        )

    for eid in ("FT-B12-ALONE", "FT-B12-DUP-ALONE", "FT-B13-LIST", "FT-QUOTE-TREE"):
        err_r4 = _dispatch_call_tool("kb_graph_step_tree", {"vault": str(vault), "tree": eid})
        _assert_bounded_error(err_r4, forbidden="R1")

    for eid in ("FT-B12-COMB", "FT-B12-DUP-COMB"):
        ok_b12 = _dispatch_call_tool("kb_graph_step_tree", {"vault": str(vault), "tree": eid})
        assert ok_b12.isError is False
        p_b12 = _extract_payload(ok_b12)
        assert p_b12["remaining_paths"] == 1
        assert [row["id"] for row in p_b12["rows"]["items"]] == ["ACTUAL"]

        ok_b12_px200 = _dispatch_call_tool(
            "kb_graph_step_tree", {"vault": str(vault), "tree": eid, "scope": "PX-200"}
        )
        assert ok_b12_px200.isError is False
        assert _extract_payload(ok_b12_px200)["remaining_paths"] == 0

    # Refined Option C FastMCP cases: 2-space top-level fence with col-0 marker -> error;
    # blockquote `> ~~~` fence and 4-space indented ``` before top-level tree -> only ACTUAL.
    ind2_fence = (
        "  ```markdown\n"
        "<!-- octopus:tree -->\n"
        "| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope | Note |\n"
        "|---|---|---|---|---|---|---|---|\n"
        "| R1 | Wear | Race |  | 1 mm | hot | PX-100 | fake |\n"
        "  ```\n"
    )
    quote_fence_real = (
        "> ~~~markdown\n"
        + "\n".join(f"> {ln}" for ln in b10_six_rows)
        + "\n> ~~~\n"
        + b10_real_tail
    )
    ind4_fence_real = (
        "Example:\n\n"
        "    ```markdown\n"
        "    <!-- octopus:tree -->\n"
        "    | ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope | Note |\n"
        "    |---|---|---|---|---|---|---|---|\n"
        "    | R1 | Wear | Race |  | 1 mm | hot | PX-100 | fake |\n"
        + b10_real_tail
    )
    for eid, fname, body in (
        ("FT-MCP-IND2-FENCE", "mcp-ind2-fence.md", ind2_fence),
        ("FT-MCP-QUOTE-FENCE", "mcp-quote-fence.md", quote_fence_real),
        ("FT-MCP-IND4-FENCE", "mcp-ind4-fence.md", ind4_fence_real),
    ):
        (vault / "wiki" / "trees" / fname).write_text(
            "---\n"
            f'title: "{eid}"\n'
            "type: entity\nlang: en\nrole: entity\nlayer: wiki\n"
            'summary: "Refined Option C MCP check."\n'
            "tags: []\n"
            "entity_type: fault_tree\n"
            f"entity_id: {eid}\n"
            "---\n"
            + body,
            encoding="utf-8",
        )
    err_ind2 = _dispatch_call_tool("kb_graph_step_tree", {"vault": str(vault), "tree": "FT-MCP-IND2-FENCE"})
    _assert_bounded_error(err_ind2, forbidden="R1")
    for eid in ("FT-MCP-QUOTE-FENCE", "FT-MCP-IND4-FENCE"):
        ok_extra = _dispatch_call_tool("kb_graph_step_tree", {"vault": str(vault), "tree": eid})
        assert ok_extra.isError is False
        p_extra = _extract_payload(ok_extra)
        assert p_extra["remaining_paths"] == 1
        assert [row["id"] for row in p_extra["rows"]["items"]] == ["ACTUAL"]

    # Valid call immediately succeeds on the SAME server afterwards
    ok = _dispatch_call_tool("kb_graph_step_tree", {"vault": str(vault), "tree": "FT-501"})
    assert ok.isError is False
    assert _extract_payload(ok)["remaining_paths"] == 6
