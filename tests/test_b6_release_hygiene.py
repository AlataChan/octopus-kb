"""B6 regression tests: version, --version, derived User-Agent, CHANGELOG, and README release hygiene."""

from __future__ import annotations

import io
import re
import tomllib
import urllib.request
from pathlib import Path

import pytest

import octopus_kb_compound
from octopus_kb_compound import ingest
from octopus_kb_compound.cli import main as cli_main
from octopus_kb_compound.llm import ChatClient, ChatRequest


REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_PKG = REPO_ROOT / "src" / "octopus_kb_compound"


def test_pyproject_version_is_0_10_0():
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert data["project"]["version"] == "0.10.0"
    mcp_data = tomllib.loads((REPO_ROOT / "mcp" / "pyproject.toml").read_text(encoding="utf-8"))
    assert "octopus-kb>=0.10.0" in mcp_data["project"]["dependencies"]


def test_package_exposes_version_from_metadata():
    assert hasattr(octopus_kb_compound, "__version__")
    assert "__version__" in octopus_kb_compound.__all__
    assert octopus_kb_compound.__version__ == "0.10.0"


def test_cli_version_flag_outputs_version_and_exits_0(capsys):
    with pytest.raises(SystemExit) as caught:
        cli_main(["--version"])
    assert caught.value.code == 0
    out = capsys.readouterr().out.strip()
    assert out == f"octopus-kb {octopus_kb_compound.__version__}"


def test_llm_and_ingest_user_agent_derived_from_version_and_no_hardcoded_0_6(monkeypatch):
    captured_llm: dict = {}

    def fake_transport(method, url, headers, body, timeout):
        captured_llm.update(headers)
        return 200, {"choices": [{"message": {"content": "ok"}}], "model": "m", "usage": {}}

    client = ChatClient(base_url="http://localhost:11434/v1", default_model="m", transport=fake_transport)
    client.chat(ChatRequest(messages=[{"role": "user", "content": "hi"}]))
    assert captured_llm.get("User-Agent") == f"octopus-kb/{octopus_kb_compound.__version__}"

    captured_ingest: dict = {}

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=30):
        captured_ingest["ua"] = req.get_header("User-agent")
        return _FakeResp(b"# Example\n\nBody.\n")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    ingest.fetch_url_as_markdown("https://example.com/page")
    assert captured_ingest["ua"] == f"octopus-kb/{octopus_kb_compound.__version__}"

    # No Python source file under src/octopus_kb_compound/ hardcodes "0.6"
    hardcoded = []
    for py_file in sorted(SRC_PKG.rglob("*.py")):
        text = py_file.read_text(encoding="utf-8")
        if re.search(r'["\'](?:octopus-kb/)?0\.6(?:\.\d+)?["\']', text):
            hardcoded.append(py_file.relative_to(REPO_ROOT).as_posix())
    assert hardcoded == [], f"hardcoded 0.6 version strings found in: {hardcoded}"


_HEADER_0100 = re.compile(r"^## \[0\.10\.0\] - 2026-12-22$", re.M)
_HEADER_090 = re.compile(r"^## \[0\.9\.0\] - 2026-12-21$", re.M)
_HEADER_080 = re.compile(r"^## \[0\.8\.0\] - 2026-12-21$", re.M)
_HEADER_070 = re.compile(r"^## \[0\.7\.0\] - (?:Unreleased|\d{4}-\d{2}-\d{2})$", re.M)
_HEADER_062 = re.compile(r"^## \[0\.6\.2\] - (?:Unreleased|\d{4}-\d{2}-\d{2})$", re.M)


def test_changelog_has_0_10_0_release_header_and_mcp_floor():
    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "## [0.10.0] - Unreleased" not in changelog
    match_0100 = _HEADER_0100.search(changelog)
    match_090 = _HEADER_090.search(changelog)
    assert match_0100, "CHANGELOG.md lacks ## [0.10.0] - 2026-12-22"
    assert match_090 and match_0100.start() < match_090.start(), "0.10.0 must appear above 0.9.0"
    sec_0100 = changelog[match_0100.end():match_090.start()]
    for needle in (
        "top-level-only",
        "DOMAIN_TREE_PARSE_ERROR",
        "graph step-tree",
        "kb_graph_step_tree",
        "export-wiki --materialize",
        "octopus-kb>=0.10.0",
        "Known limitations",
        "U+000C",
        "U+0085",
        "U+2028",
    ):
        assert needle in sec_0100, f"CHANGELOG [0.10.0] missing {needle!r}"


def test_changelog_has_0_9_0_release_header_and_mcp_floor():
    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    match_090 = _HEADER_090.search(changelog)
    match_080 = _HEADER_080.search(changelog)
    assert match_090, "CHANGELOG.md lacks ## [0.9.0] - 2026-12-21"
    assert match_080 and match_090.start() < match_080.start(), "0.9.0 must appear above 0.8.0"
    sec_090 = changelog[match_090.end():match_080.start()]
    for needle in (
        "domain-schema",
        "scope_aliases",
        "mutually_exclusive_scopes",
        "graph resolve",
        "graph traverse",
        "kb_graph_resolve",
        "kb_graph_traverse",
        "octopus-kb>=0.9.0",
    ):
        assert needle in sec_090, f"CHANGELOG [0.9.0] missing {needle!r}"
    for forbidden in ("step-tree", "kb_graph_step_tree", "materialize"):
        assert forbidden not in sec_090, f"CHANGELOG [0.9.0] must not mention held item {forbidden!r}"


def _section_070(changelog: str) -> str:
    match = _HEADER_070.search(changelog)
    assert match, "CHANGELOG.md lacks a 0.7.0 header (Unreleased or dated)"
    match_062 = _HEADER_062.search(changelog)
    assert match_062 and match.start() < match_062.start(), "0.7.0 must appear above 0.6.2"
    return changelog[match.end():match_062.start()]


def _section_062(changelog: str) -> str:
    match = _HEADER_062.search(changelog)
    assert match, "CHANGELOG.md lacks a 0.6.2 header (Unreleased or dated)"
    return changelog[match.end():].split("## [0.6.1]", 1)[0]


def test_changelog_has_0_7_0_and_0_6_2_and_0_6_1_contract_changes():
    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert _HEADER_070.search(changelog)
    assert _HEADER_062.search(changelog)
    assert "## [0.6.1] - 2026-12-16" in changelog
    assert "Documented limitations planned for v0.6.2" not in changelog

    sec_070 = _section_070(changelog)
    for needle in (
        "yamlcodec.py",
        "parse_wikilinks",
        "120 UTF-8",
        "ingest.max_file_bytes",
        "ingest_file_too_large:<bytes>><limit>",
        "legacy_txn_superseded:<id>@a<N>",
        "apply_log_invalid_attempt:<id>",
    ):
        assert needle in sec_070, f"CHANGELOG [0.7.0] missing {needle!r}"

    sec_062 = _section_062(changelog)
    for needle in (
        "V1",
        "orphan_transaction:<id>.a<N>",
        "legacy_txn_ambiguous:<id>",
        "V2",
        "apply_log_torn",
        "V3",
        "unexpected_txn_entry:<name>",
        "V4",
        "no planned fix",
        "B3",
        "B7",
    ):
        assert needle in sec_062, f"CHANGELOG [0.6.2] missing {needle!r}"

    sec_061 = changelog.split("## [0.6.1]", 1)[1].split("## [0.6.0]", 1)[0]
    for needle in (
        "Phase 1c",
        "Phase 2a",
        "multi-term",
        "D7",
        "D8",
        "source_missing",
        "PPTX",
        "rules.yaml",
        "proposal ID",
        "Gov-auth",
        "issued_at",
        "no planned fix",
    ):
        assert needle in sec_061, f"CHANGELOG [0.6.1] missing {needle!r}"


def test_readme_version_pptx_note_gov_auth_and_chinese_lines_intact():
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "**Version:** 0.6.1" in readme
    assert "**Version:** 0.6.0" not in readme
    assert "中文入门：[资料怎样变成知识百科](docs/user-workflow.md)" in readme
    assert "新手流程图" in readme

    ingest_section = readme.split("### Ingestion", 1)[1].split("### Migration", 1)[0]
    assert "PPTX" in ingest_section or ".pptx" in ingest_section

    assert "Gov-auth" in readme or ("publish" in readme and "issued_at" in readme)
    assert "docs/recovery.md" in readme


def test_recovery_guide_exists_and_is_linked_from_readme_and_changelog():
    guide = (REPO_ROOT / "docs" / "recovery.md").read_text(encoding="utf-8")
    for needle in (
        "octopus-kb recover --vault <vault> -- <id>",
        "legacy-quarantine",
        "orphan_transaction",
        "legacy_txn_ownership_unproven",
        "legacy_txn_evidence_missing",
        "legacy_txn_superseded",
        "rolled_back_with_conflicts",
        ".octopus-kb/txn/<id>.a<N>",
        "let sync finish",
        "Pause sync clients",
    ):
        assert needle in guide, f"docs/recovery.md missing {needle!r}"
    assert guide.index("let sync finish") < guide.index("Pause sync clients")

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    sec_062 = _section_062(changelog)
    assert "docs/recovery.md" in readme
    assert "docs/recovery.md" in sec_062
    assert "legacy-quarantine" in sec_062
    assert "legacy_txn_evidence_missing:<id>" in sec_062
    assert "legacy_txn_superseded:<id>@a<N>" in sec_062
    assert "ingest_vault_required" in sec_062
    assert "rolled_back_with_conflicts" in sec_062 and "conflicting paths' backups" in sec_062
