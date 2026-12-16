"""Tier B round 3 regression tests for C1 (served-model identity) and C2 (active configured credential)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from octopus_kb_compound import cli, config, controls, llm, propose as pr
from octopus_kb_mcp import cli as mcp_cli
from octopus_kb_mcp import tools as mcp_tools
from tests.test_phase1c_controls import _ACCOUNTING, _install_transport, _proposal, _vault


REMOTE = "https://remote.example.invalid/v1"
LOOPBACK = "http://127.0.0.1:11434/v1"
MODEL = "qwen2.5:7b-instruct"
POLICY_ENV = "OCTOPUS_KB_MODEL_POLICY"
OPAQUE_KEY = "opaqueSyntheticCredential" + "7" * 25 + "SyntheticTrailingSegment"


def _configure(
    tmp_path: Path,
    monkeypatch,
    endpoint: str = REMOTE,
    *,
    model: str = MODEL,
    api_key: str = OPAQUE_KEY,
) -> Path:
    cfg = tmp_path / "external.toml"
    cfg.write_text(
        'version = 1\n[llm]\ndefault_profile = "test"\n'
        '[llm.profiles.test]\napi_key_env = "TEST_R3_C12_KEY"\n'
        f"base_url = {json.dumps(endpoint)}\n"
        f"model = {json.dumps(model)}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OCTOPUS_KB_CONFIG", str(cfg))
    monkeypatch.setenv("TEST_R3_C12_KEY", api_key)
    monkeypatch.setenv(
        POLICY_ENV,
        json.dumps(
            {
                "endpoints": [
                    {
                        "name": "test",
                        "base_url": endpoint,
                        "model": model,
                        "accounting": _ACCOUNTING,
                    }
                ]
            }
        ),
    )
    return cfg


def _files_containing(vault: Path, token: str) -> list[str]:
    needle = token.encode("utf-8")
    return sorted(
        p.relative_to(vault).as_posix()
        for p in vault.rglob("*")
        if p.is_file() and needle in p.read_bytes()
    )


# --- C1: Served-model identity ---


@pytest.mark.parametrize(
    "bad_served",
    [
        "different provider model (v2)",
        "model with spaces",
        "bad$model!",
        "a" * 129,
        controls.INVALID_SERVED_MODEL,
        12345,
        ["not-a-str"],
        "sk-proj-SYNTHETICKey123456789_",
        OPAQUE_KEY,
    ],
)
def test_c1_invalid_served_model_fails_closed_with_no_allowlist_snippet(tmp_path, monkeypatch, bad_served):
    vault, raw = _vault(tmp_path)
    _configure(tmp_path, monkeypatch, REMOTE)
    payload = json.loads(_proposal("unused"))
    payload["model"] = bad_served
    _install_transport(monkeypatch, [json.dumps(payload)])

    with pytest.raises(pr.ProposeRuntimeError) as err:
        pr.propose_from_raw(raw, vault)
    msg = str(err.value)
    assert "served_model_invalid" in msg
    assert "OCTOPUS_KB_MODEL_POLICY=" not in msg
    assert OPAQUE_KEY not in msg
    assert "sk-proj-SYNTHETICKey123456789_" not in msg
    proposals_dir = vault / ".octopus-kb" / "proposals"
    assert not proposals_dir.exists() or list(proposals_dir.glob("*.json")) == []
    interp_dir = vault / ".octopus-kb" / "interpretations"
    assert not interp_dir.exists() or list(interp_dir.rglob("*.json")) == []


def test_c1_placeholder_rejected_in_policy_profile_and_client(tmp_path, monkeypatch):
    vault, raw = _vault(tmp_path)
    placeholder = controls.INVALID_SERVED_MODEL
    _configure(tmp_path, monkeypatch, REMOTE, model=placeholder)

    with pytest.raises(controls.PolicyError):
        controls.load_policy()
    with pytest.raises(config.ConfigError):
        config.load_config(vault)
    with pytest.raises(ValueError):
        llm.ChatClient(REMOTE, default_model=placeholder)
    with pytest.raises(pr.ProposeInputError):
        pr.propose_from_raw(raw, vault)


def test_c1_raw_served_name_compared_before_display_sanitising(tmp_path, monkeypatch):
    """Valid mismatched raw served name still reports served_model_mismatch with exact raw allowlist snippet."""
    vault, raw = _vault(tmp_path)
    _configure(tmp_path, monkeypatch, REMOTE)
    payload = json.loads(_proposal("unused"))
    payload["model"] = "provider-model/v2:latest"
    _install_transport(monkeypatch, [json.dumps(payload)])

    with pytest.raises(pr.ProposeRuntimeError) as err:
        pr.propose_from_raw(raw, vault)
    msg = str(err.value)
    assert "served_model_mismatch" in msg
    assert "provider-model/v2:latest" in msg
    assert "OCTOPUS_KB_MODEL_POLICY='" in msg


# --- C2: Exact configured credential outbound masking & output rejection ---


@pytest.mark.parametrize("endpoint", [LOOPBACK, REMOTE])
@pytest.mark.parametrize("via", ["library", "cli", "mcp", "wrapper"])
@pytest.mark.parametrize("note_fmt", ["plain", "json"])
def test_c2_active_secret_masked_in_outbound_notes_every_path(
    tmp_path, monkeypatch, capsys, endpoint, via, note_fmt
):
    vault, raw = _vault(tmp_path)
    _configure(tmp_path, monkeypatch, endpoint)
    if note_fmt == "plain":
        raw.write_text(f"The configuration value was {OPAQUE_KEY}\n", encoding="utf-8")
    else:
        raw.write_text(json.dumps({"api_key": OPAQUE_KEY}) + "\n", encoding="utf-8")
    calls = _install_transport(monkeypatch, [_proposal("ok")])

    if via == "library":
        pr.propose_from_raw(raw, vault)
    elif via == "cli":
        assert cli.main(["propose", str(raw), "--vault", str(vault), "--json"]) == 0
    elif via == "mcp":
        mcp_tools.propose(vault, str(raw))
    else:
        assert mcp_cli.main(["propose", "--vault", str(vault), "--raw-path", str(raw)]) == 0

    assert len(calls) == 1
    outbound = calls[0]["messages"][0]["content"]
    assert OPAQUE_KEY not in outbound
    assert "[REDACTED_SECRET]" in outbound
    out_err = capsys.readouterr()
    assert OPAQUE_KEY not in out_err.out and OPAQUE_KEY not in out_err.err
    assert _files_containing(vault, OPAQUE_KEY) == ["raw/demo.md"]


@pytest.mark.parametrize("via", ["library", "cli", "mcp", "wrapper"])
def test_c2_model_reply_echoing_active_credential_rejected_before_publish(tmp_path, monkeypatch, capsys, via):
    vault, raw = _vault(tmp_path)
    _configure(tmp_path, monkeypatch, REMOTE)
    wiki_before = {p.relative_to(vault).as_posix(): p.read_bytes() for p in (vault / "wiki").rglob("*") if p.is_file()}

    expected_content_holder: list[str] = []

    def respond(method, url, headers, body, timeout):
        ticket = headers["Authorization"].split(" ", 1)[1]
        response = json.loads(_proposal("unused"))
        proposal = json.loads(response["choices"][0]["message"]["content"])
        proposal["operations"][0].update(confidence=0.5, entry=f"Reference: {ticket}")
        content = json.dumps(proposal)
        expected_content_holder.append(content)
        response["choices"][0]["message"]["content"] = content
        return 200, response

    monkeypatch.setattr(llm, "_default_transport", lambda: respond)

    if via == "library":
        with pytest.raises(pr.ProposeRuntimeError, match="model_output_contains_credential"):
            pr.propose_from_raw(raw, vault)
    elif via == "mcp":
        with pytest.raises(pr.ProposeRuntimeError, match="model_output_contains_credential"):
            mcp_tools.propose(vault, str(raw))
    elif via == "cli":
        assert cli.main(["propose", str(raw), "--vault", str(vault), "--json"]) == 1
        err = capsys.readouterr().err
        assert "model_output_contains_credential" in err
        assert OPAQUE_KEY not in err
    else:
        assert mcp_cli.main(["propose", "--vault", str(vault), "--raw-path", str(raw)]) == 1
        err = capsys.readouterr().err
        assert "model_output_contains_credential" in err
        assert OPAQUE_KEY not in err

    # Nothing published: no proposal, inbox item, replay/interpretation record, rejection copy, or wiki write
    for subdir in ("proposals", "inbox", "interpretations", "audit"):
        d = vault / ".octopus-kb" / subdir
        assert not d.exists() or list(d.rglob("*.json")) == [], f"unexpected files in {subdir}"
    wiki_after = {p.relative_to(vault).as_posix(): p.read_bytes() for p in (vault / "wiki").rglob("*") if p.is_file()}
    assert wiki_after == wiki_before

    # Only sha256 and byte_length persisted in metadata-only rejection record
    rej_files = list((vault / ".octopus-kb" / "rejections").glob("*-model_output_contains_credential.json"))
    assert len(rej_files) == 1
    rej = json.loads(rej_files[0].read_text(encoding="utf-8"))
    raw_out = expected_content_holder[0].encode("utf-8")
    assert set(rej.keys()) == {"reason", "byte_length", "sha256"}
    assert rej["reason"] == "model_output_contains_credential"
    assert rej["byte_length"] == len(raw_out)
    assert rej["sha256"] == hashlib.sha256(raw_out).hexdigest()
    assert _files_containing(vault, OPAQUE_KEY) == []


def test_c2_direct_chat_client_rejects_active_credential_in_model_output():
    def respond(method, url, headers, body, timeout):
        return 200, {
            "model": MODEL,
            "choices": [{"message": {"content": f"Echoed: {OPAQUE_KEY}"}}],
        }

    client = llm.ChatClient(REMOTE, api_key=OPAQUE_KEY, default_model=MODEL, transport=respond)
    with pytest.raises(llm.LLMError, match="model_output_contains_credential") as err:
        client.chat(llm.ChatRequest(messages=[{"role": "user", "content": "hi"}]))
    assert OPAQUE_KEY not in str(err.value)
    assert err.value.body_length == len(f"Echoed: {OPAQUE_KEY}".encode("utf-8"))
    assert err.value.body_sha256 == hashlib.sha256(f"Echoed: {OPAQUE_KEY}".encode("utf-8")).hexdigest()
