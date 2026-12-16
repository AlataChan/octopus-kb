"""Tier B round 3 regression tests for C10 (redaction scope docs and RFC 6901 root JSON pointer)."""

from __future__ import annotations

import json
from pathlib import Path

from octopus_kb_compound import controls, proposals
from octopus_kb_compound import cli
from tests.test_phase1c_controls import _ACCOUNTING, _install_transport, _proposal, _vault


REPO_ROOT = Path(__file__).resolve().parents[1]


def test_c10_json_pointer_root_is_empty_string(tmp_path, monkeypatch, capsys):
    assert proposals.validate_proposal_error_paths({}) == [""]
    assert proposals.validate_proposal_error_paths([]) == [""]
    assert proposals.validate_proposal_error_paths("bad") == [""]
    assert proposals._json_pointer([]) == ""
    assert proposals._json_pointer(["operations", 0, "op"]) == "/operations/0/op"

    vault, raw = _vault(tmp_path)
    cfg = tmp_path / "external.toml"
    cfg.write_text(
        'version = 1\n[llm]\ndefault_profile = "test"\n'
        '[llm.profiles.test]\nbase_url = "https://remote.example.invalid/v1"\n'
        'model = "qwen2.5:7b-instruct"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("OCTOPUS_KB_CONFIG", str(cfg))
    monkeypatch.setenv(
        "OCTOPUS_KB_MODEL_POLICY",
        json.dumps(
            {
                "endpoints": [
                    {
                        "name": "test",
                        "base_url": "https://remote.example.invalid/v1",
                        "model": "qwen2.5:7b-instruct",
                        "accounting": _ACCOUNTING,
                    }
                ]
            }
        ),
    )
    data = json.loads(_proposal("unused"))
    data["choices"][0]["message"]["content"] = json.dumps(["not-an-object"])
    _install_transport(monkeypatch, [json.dumps(data)])
    assert cli.main(["propose", str(raw), "--vault", str(vault), "--json"]) == 1
    capsys.readouterr()
    rej_file = next((vault / ".octopus-kb" / "rejections").glob("*-schema_invalid.json"))
    rej = json.loads(rej_file.read_text(encoding="utf-8"))
    assert rej["error_paths"] == [""]


def test_c10_readme_documents_best_effort_redaction_rules_boundary_and_known_gaps():
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert controls.scan_text(readme, "enforce") == (readme, 0)

    config_section = readme.split("## Configuration", 1)[1].split("## Validator Rules", 1)[0]
    low = config_section.lower()
    # Best-effort framing and protection boundary
    assert "best-effort" in low
    assert "pattern-based" in low
    assert "allowlist" in low
    assert "active" in low and "scrub" in low and "reject" in low
    assert "model_output_contains_credential" in config_section
    assert "served_model_invalid" in config_section
    # Exact detection rule
    assert "same line" in low
    assert "8" in config_section
    assert "digit" in low and "punctuation" in low
    assert "end of line" in low
    # Known gaps
    assert "inline-code" in low
    assert "split continuation" in low
    assert "encoded query" in low
    assert "short" in low


def test_c10_changelog_documents_best_effort_redaction_rules_boundary_and_known_gaps():
    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert controls.scan_text(changelog, "enforce") == (changelog, 0)

    sec_061 = changelog.split("## [0.6.1] - Unreleased", 1)[1].split("## [0.6.0]", 1)[0]
    low = sec_061.lower()
    assert "best-effort" in low
    assert "pattern-based" in low
    assert "allowlist" in low
    assert "model_output_contains_credential" in sec_061
    assert "served_model_invalid" in sec_061
    assert "same line" in low
    assert "8" in sec_061
    assert "digit" in low and "punctuation" in low
    assert "end of line" in low
    assert "inline-code" in low
    assert "split continuation" in low
    assert "encoded query" in low
    assert "short" in low
