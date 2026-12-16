"""Tier B round 2 documentation tests (R-D credential-free endpoints & N1 managed approval wording)."""

from __future__ import annotations

from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]


def test_readme_documents_credential_free_endpoints_and_managed_source_authority():
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")

    config_section = readme.split("## Configuration", 1)[1].split("## Validator Rules", 1)[0]
    assert "userinfo" in config_section.lower()
    assert "api_key_env" in config_section
    assert "OCTOPUS_KB_MODEL_POLICY" in config_section
    assert "<invalid served model name>" in config_section

    ingress = readme.split("## Phase 1c vault ingress", 1)[1].split("## Status", 1)[0]
    assert "valid lineage" in ingress
    assert "may require approval" in ingress
    assert "activation authority" in ingress


def test_changelog_documents_credential_free_endpoints_and_round2_hardening():
    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    sec_061 = changelog.split("## [0.6.1] - Unreleased", 1)[1].split("## [0.6.0]", 1)[0]
    assert "Credential-free endpoints" in sec_061
    assert "userinfo" in sec_061
    assert "safe_diag" in sec_061
    assert "inbox --review" in sec_061
