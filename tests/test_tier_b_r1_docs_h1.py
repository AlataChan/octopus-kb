"""Tier B round 1 regression tests for docs nits, H1 fenced-block skipping, and CHANGELOG v0.7 items."""

from __future__ import annotations

from pathlib import Path

import pytest

from octopus_kb_compound.frontmatter import parse_document
from octopus_kb_compound.ingest import _extract_title
from octopus_kb_mcp import tools as mcp_tools
from tests.test_apply import _seed


REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "markdown,expected",
    [
        ("# Expected\n", "Expected"),
        ("```sh\n# example comment\n```\n# Actual heading\n", "Actual heading"),
        ("~~~bash\n# tilde comment\n~~~\n# Real Title\n", "Real Title"),
        ("````markdown\n```\n# nested comment\n```\n````\n# Outer Title\n", "Outer Title"),
        ("```sh\n# only inside fence\n```\nBody without heading.\n", None),
        ("```sh\n# unclosed fence comment\n", None),
    ],
)
def test_h1_extractor_skips_fenced_code_blocks(markdown, expected):
    assert _extract_title(markdown) == expected


def test_mcp_ingest_skips_shell_comment_in_fenced_block_for_title(tmp_path):
    vault = _seed(tmp_path)
    md = "```sh\n# example comment\n```\n# Actual heading\n\nBody.\n"
    res = mcp_tools.ingest(vault, md)
    assert res["path"] == "raw/actual-heading.md"
    fm, _ = parse_document((vault / res["path"]).read_text(encoding="utf-8"))
    assert fm["title"] == "Actual heading"


def test_readme_prompt_location_served_model_default_managed_approval_and_layout():
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")

    # Packaged prompt location (not stale "edit `prompts/propose.md`")
    assert "edit `prompts/propose.md`" not in readme
    assert "src/octopus_kb_compound/_prompts/propose.md" in readme

    # Missing served model defaults to requested model
    assert "omits `model`" in readme or "missing" in readme.split("Served-model equality", 1)[1].split("\n\n", 1)[0]

    # Managed sources can require approval
    ingress = readme.split("## Phase 1c vault ingress", 1)[1].split("## Status", 1)[0]
    assert "parser-managed" in ingress or "managed" in ingress
    assert "approval" in ingress

    # Layout distinguishes txn/ (apply workspace) from staging/ (envelope staging)
    layout = readme.split("## Vault Layout", 1)[1].split("---", 1)[0]
    assert "staging/           # in-flight apply workspace" not in layout
    assert "txn/" in layout
    assert "staging/" in layout


def test_changelog_documents_v07_deferred_nits():
    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    sec_061 = changelog.split("## [0.6.1] - Unreleased", 1)[1].split("## [0.6.0]", 1)[0]
    assert "v0.7" in sec_061
    assert "padding" in sec_061
    assert "outside_root" in sec_061
    assert "fractional" in sec_061
