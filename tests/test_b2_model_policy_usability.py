"""B2 regression tests: model policy denial UX, runnable README default, served_model_mismatch (R2.1, R2.4, D4, F11)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from octopus_kb_compound.cli import main as cli_main
from octopus_kb_compound.propose import ProposeDeferred, ProposeRuntimeError, propose_from_raw
from tests.test_phase1c_controls import _install_transport, _proposal, _vault


REPO_ROOT = Path(__file__).resolve().parents[1]


def _extract_policy_snippet(message: str) -> str:
    match = re.search(r"OCTOPUS_KB_MODEL_POLICY='([^']+)'", message)
    assert match is not None, f"missing copy-paste OCTOPUS_KB_MODEL_POLICY snippet in: {message!r}"
    # Must be valid JSON
    json.loads(match.group(1))
    return match.group(1)


def _proposal_for_model(proposal_id: str, served_model: str) -> bytes:
    body = json.loads(_proposal(proposal_id).decode("utf-8"))
    body["model"] = served_model
    return json.dumps(body).encode("utf-8")


def _extract_readme_config_toml() -> str:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    section = readme.split("## Configuration", 1)[1]
    match = re.search(r"```toml\n(.*?)```", section, flags=re.DOTALL)
    assert match is not None, "could not locate ```toml block under ## Configuration in README.md"
    return match.group(1)


def test_r2_1_policy_denied_message_names_profile_pair_and_working_snippet(tmp_path, monkeypatch):
    monkeypatch.delenv("OCTOPUS_KB_MODEL_POLICY", raising=False)
    monkeypatch.delenv("OCTOPUS_KB_CONFIG", raising=False)
    vault, raw = _vault(tmp_path)
    cfg = vault / ".octopus-kb" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        'version = 1\n\n'
        '[llm]\n'
        'default_profile = "local-large"\n\n'
        '[llm.profiles.local-large]\n'
        'base_url = "http://localhost:11434/v1"\n'
        'model = "qwen2.5:32b-instruct"\n',
        encoding="utf-8",
    )

    calls = _install_transport(monkeypatch, [_proposal_for_model("p-32b", "qwen2.5:32b-instruct")])
    with pytest.raises(ProposeDeferred) as caught:
        propose_from_raw(raw, vault)

    assert caught.value.reason == "policy_denied"
    assert calls == [], "fail-closed allowlist must not send before allowlisting"
    msg = str(caught.value)
    assert "local-large" in msg
    assert "http://localhost:11434/v1" in msg
    assert "qwen2.5:32b-instruct" in msg
    assert "OCTOPUS_KB_MODEL_POLICY" in msg

    snippet = _extract_policy_snippet(msg)
    monkeypatch.setenv("OCTOPUS_KB_MODEL_POLICY", snippet)
    res = propose_from_raw(raw, vault)
    assert (vault / res.path).is_file()
    assert len(calls) == 1


def test_r2_1_accounting_unavailable_message_includes_working_snippet(tmp_path, monkeypatch):
    monkeypatch.delenv("OCTOPUS_KB_CONFIG", raising=False)
    vault, raw = _vault(tmp_path)
    monkeypatch.setenv(
        "OCTOPUS_KB_MODEL_POLICY",
        json.dumps(
            {
                "endpoints": [
                    {
                        "name": "default",
                        "base_url": "http://localhost:11434/v1",
                        "model": "qwen2.5:7b-instruct",
                        "text_f4": "enforce",
                    }
                ]
            }
        ),
    )
    calls = _install_transport(monkeypatch, [_proposal("p-acct")])
    with pytest.raises(ProposeDeferred) as caught:
        propose_from_raw(raw, vault)

    assert caught.value.reason == "accounting_unavailable"
    assert calls == []
    msg = str(caught.value)
    assert "default" in msg
    assert "http://localhost:11434/v1" in msg
    assert "qwen2.5:7b-instruct" in msg
    assert "OCTOPUS_KB_MODEL_POLICY" in msg

    snippet = _extract_policy_snippet(msg)
    monkeypatch.setenv("OCTOPUS_KB_MODEL_POLICY", snippet)
    res = propose_from_raw(raw, vault)
    assert (vault / res.path).is_file()
    assert len(calls) == 1


def test_r2_1_cli_stderr_prints_actionable_policy_denial(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("OCTOPUS_KB_MODEL_POLICY", raising=False)
    monkeypatch.delenv("OCTOPUS_KB_CONFIG", raising=False)
    vault, raw = _vault(tmp_path)
    cfg = vault / ".octopus-kb" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        'version = 1\n\n'
        '[llm]\n'
        'default_profile = "cloud-cheap"\n\n'
        '[llm.profiles.cloud-cheap]\n'
        'base_url = "https://api.deepseek.com/v1"\n'
        'model = "deepseek-chat"\n',
        encoding="utf-8",
    )
    rc = cli_main(["propose", str(raw), "--vault", str(vault)])
    assert rc == 1
    err = capsys.readouterr().err
    assert "cloud-cheap" in err
    assert "https://api.deepseek.com/v1" in err
    assert "deepseek-chat" in err
    _extract_policy_snippet(err)


def test_readme_default_config_example_is_runnable_and_policy_format_documented(tmp_path, monkeypatch):
    monkeypatch.delenv("OCTOPUS_KB_MODEL_POLICY", raising=False)
    monkeypatch.delenv("OCTOPUS_KB_CONFIG", raising=False)
    vault, raw = _vault(tmp_path)
    cfg = vault / ".octopus-kb" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(_extract_readme_config_toml(), encoding="utf-8")

    calls = _install_transport(monkeypatch, [_proposal("p-readme-default")])
    res = propose_from_raw(raw, vault)
    assert (vault / res.path).is_file()
    assert len(calls) == 1

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    config_section = readme.split("## Configuration", 1)[1].split("## Validator Rules", 1)[0]
    assert "OCTOPUS_KB_MODEL_POLICY" in config_section
    assert "byte_bounded" in config_section
    assert "endpoints" in config_section
    assert "qwen2.5:32b-instruct" in config_section


def test_r2_4_served_model_mismatch_reports_requested_served_and_allowlist_guidance(tmp_path, monkeypatch):
    monkeypatch.delenv("OCTOPUS_KB_CONFIG", raising=False)
    vault, raw = _vault(tmp_path)
    cfg = vault / ".octopus-kb" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        'version = 1\n\n'
        '[llm]\n'
        'default_profile = "openai-mini"\n\n'
        '[llm.profiles.openai-mini]\n'
        'base_url = "https://api.openai.com/v1"\n'
        'model = "gpt-4o-mini"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv(
        "OCTOPUS_KB_MODEL_POLICY",
        json.dumps(
            {
                "endpoints": [
                    {
                        "name": "openai-mini",
                        "base_url": "https://api.openai.com/v1",
                        "model": "gpt-4o-mini",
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
        ),
    )

    served = "gpt-4o-mini-2024-07-18"
    _install_transport(monkeypatch, [_proposal_for_model("p-snap", served)])
    with pytest.raises(ProposeRuntimeError) as caught:
        propose_from_raw(raw, vault)

    msg = str(caught.value)
    assert "served_model_mismatch" in msg
    assert "gpt-4o-mini" in msg
    assert served in msg
    assert "openai-mini" in msg
    snippet = _extract_policy_snippet(msg)
    parsed = json.loads(snippet)
    assert parsed["endpoints"][0]["model"] == served
    assert parsed["endpoints"][0]["base_url"] == "https://api.openai.com/v1"

    # Applying the suggested snippet + model name makes it succeed
    cfg.write_text(
        'version = 1\n\n'
        '[llm]\n'
        'default_profile = "openai-mini"\n\n'
        '[llm.profiles.openai-mini]\n'
        'base_url = "https://api.openai.com/v1"\n'
        f'model = "{served}"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("OCTOPUS_KB_MODEL_POLICY", snippet)
    _install_transport(monkeypatch, [_proposal_for_model("p-snap-ok", served)])
    res = propose_from_raw(raw, vault)
    assert (vault / res.path).is_file()


def test_f11_served_model_match_not_added_in_v061():
    controls_src = (REPO_ROOT / "src" / "octopus_kb_compound" / "controls.py").read_text(encoding="utf-8")
    propose_src = (REPO_ROOT / "src" / "octopus_kb_compound" / "propose.py").read_text(encoding="utf-8")
    assert "served_model_match" not in controls_src
    assert "served_model_match" not in propose_src
