"""RED-first regression tests for v0.7 batch 3 fix round 1: H3, H5, and propose follow-ups."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from octopus_kb_compound import controls as c, propose as p
from tests.test_phase2a_lineage import _activate_partial, _seed_wiki, world  # noqa: F401
from tests.test_v07_b3_s1_t1_proposals import (
    SERVED,
    _allow_default_endpoint,
    _install_transport,
    _ops_only_append,
    _ops_only_create,
    _vault,
    _wrap_chat,
)


def _configure_api_key_profile(
    vault: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    secret_value: str = "SimulatedOpaqueWord73",
    profile_name: str = "test",
    model_name: str = SERVED,
) -> str:
    cfg = vault / ".octopus-kb" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        "version = 1\n"
        "[llm]\n"
        f'default_profile = "{profile_name}"\n'
        f'[llm.profiles."{profile_name}"]\n'
        'base_url = "http://localhost:11434/v1"\n'
        f'model = "{model_name}"\n'
        'api_key_env = "REVIEW_SYNTHETIC"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("REVIEW_SYNTHETIC", secret_value)
    return secret_value


# --- H3: Unreadable staging directory ---


def test_h3_unreadable_staging_refuses_propose_from_part_before_write_and_send(
    world,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault, key, _ = world
    _seed_wiki(vault)
    built, _, _ = _activate_partial(vault, key)
    part = built["parts"][0]
    digest = part["part_digest"]
    _allow_default_endpoint(monkeypatch)
    calls = _install_transport(monkeypatch, [_wrap_chat(_ops_only_append())])

    stage = vault / ".octopus-kb" / "staging"
    part_propose_file = vault / ".octopus-kb" / "part-propose" / f"{digest}.md"
    assert not part_propose_file.exists()

    previous = stat.S_IMODE(stage.stat().st_mode)
    stage.chmod(0)
    try:
        with pytest.raises(p.ProposeRuntimeError, match="staging_unreadable"):
            p.propose_from_part(part, vault)
    finally:
        stage.chmod(previous)

    assert calls == []
    assert not part_propose_file.exists()


def test_h3_unreadable_staging_refuses_direct_staged_part_file_before_send(
    world,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault, key, _ = world
    _seed_wiki(vault)
    built, _, _ = _activate_partial(vault, key)
    part = built["parts"][0]
    digest = part["part_digest"]
    _allow_default_endpoint(monkeypatch)
    calls = _install_transport(monkeypatch, [_wrap_chat(_ops_only_append())])

    part_file = vault / ".octopus-kb" / "part-propose" / f"{digest}.md"
    part_file.parent.mkdir(parents=True, exist_ok=True)
    part_file.write_text(part["body"], encoding="utf-8")

    stage = vault / ".octopus-kb" / "staging"
    previous = stat.S_IMODE(stage.stat().st_mode)
    stage.chmod(0)
    try:
        with pytest.raises(p.ProposeRuntimeError, match="staging_unreadable"):
            p.propose_from_raw(part_file, vault)
    finally:
        stage.chmod(previous)

    assert calls == []


def test_h3_proven_absent_unbound_part_still_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault, _ = _vault(tmp_path)
    _allow_default_endpoint(monkeypatch)
    calls = _install_transport(monkeypatch, [_wrap_chat(_ops_only_append())])
    digest = "a" * 64
    result = p.propose_from_part({"part_digest": digest, "body": "Unbound synthetic part.\n"}, vault)
    assert result.proposal_id
    assert len(calls) == 1


# --- H5: Credentials in local metadata, normalized reply, and duplicate JSON keys ---


def test_h5a_credential_in_source_path_refused_before_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault, raw = _vault(tmp_path)
    _allow_default_endpoint(monkeypatch)
    secret = _configure_api_key_profile(vault, monkeypatch)
    src = raw.with_name(f"{secret}.md")
    raw.rename(src)
    calls = _install_transport(monkeypatch, [_wrap_chat(_ops_only_create())])

    with pytest.raises(p.ProposeInputError) as exc_info:
        p.propose_from_raw(src, vault)
    assert secret not in str(exc_info.value)
    assert calls == []
    assert not list((vault / ".octopus-kb" / "proposals").glob("*.json"))


@pytest.mark.parametrize("field", ["provenance", "profile_name", "model"])
def test_h5a_credential_in_provenance_profile_or_model_refused_before_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    vault, raw = _vault(tmp_path)
    secret = "SimulatedOpaqueWord73"
    profile_name = secret if field == "profile_name" else "test"
    model_name = secret if field == "model" else SERVED
    _configure_api_key_profile(
        vault,
        monkeypatch,
        secret_value=secret,
        profile_name=profile_name,
        model_name=model_name,
    )
    _allow_default_endpoint(monkeypatch)
    calls = _install_transport(monkeypatch, [_wrap_chat(_ops_only_append())])

    kwargs: dict = {}
    if field == "provenance":
        kwargs["provenance"] = f"prov-{secret}"
    with pytest.raises(p.ProposeInputError) as exc_info:
        p.propose_from_raw(raw, vault, **kwargs)
    assert secret not in str(exc_info.value)
    assert calls == []


def test_h5b_normalized_reply_checked_for_credentials_before_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault, _ = _vault(tmp_path)
    secret = "SimulatedOpaqueWord73"
    raw_reply = json.dumps(_ops_only_create())

    with c.secret_scope((secret,)):
        with pytest.raises(p.ProposeRuntimeError, match="model_output_contains_credential"):
            p._validate_selected_proposal(
                vault,
                raw_reply,
                proposal_id="p" * 64,
                raw_rel_path=f"raw/{secret}.md",
                raw_sha="b" * 64,
                profile_key="test",
                model=SERVED,
                prompt_sha="c" * 64,
            )

    rejections = list((vault / ".octopus-kb" / "rejections").glob("*-model_output_contains_credential.json"))
    assert len(rejections) == 1
    rej_text = rejections[0].read_text(encoding="utf-8")
    assert secret not in rej_text
    rej_data = json.loads(rej_text)
    assert set(rej_data.keys()) == {"reason", "byte_length", "sha256"}


def test_h5c_escaped_credential_in_duplicate_key_is_rejected_and_not_persisted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault, raw = _vault(tmp_path)
    _allow_default_endpoint(monkeypatch)
    secret = _configure_api_key_profile(vault, monkeypatch)
    esc = "".join(f"\\u{ord(ch):04x}" for ch in secret)
    reply = '{"id":"' + esc + '","id":"x",' + json.dumps(_ops_only_append())[1:]
    _install_transport(monkeypatch, [_wrap_chat(reply)])

    with pytest.raises(p.ProposeRuntimeError, match="model_output_contains_credential"):
        p.propose_from_raw(raw, vault)

    assert not list((vault / ".octopus-kb" / "proposals").glob("*.json"))
    rejections = list((vault / ".octopus-kb" / "rejections").glob("*.json"))
    assert len(rejections) == 1
    rej_text = rejections[0].read_text(encoding="utf-8")
    assert secret not in rej_text
    assert set(json.loads(rej_text).keys()) == {"reason", "byte_length", "sha256"}


@pytest.mark.parametrize(
    "reply",
    [
        '{"id":"first","id":"second","operations":[{"op":"append_log","target_path":"wiki/LOG.md","entry":"x","rationale":"r","confidence":0.9}]}',
        '{"operations":[{"op":"append_log","op":"append_log","target_path":"wiki/LOG.md","entry":"x","rationale":"r","confidence":0.9}]}',
    ],
)
def test_h5c_duplicate_json_keys_rejected_on_fresh_and_stored_replies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reply: str
) -> None:
    vault, raw = _vault(tmp_path)
    _allow_default_endpoint(monkeypatch)
    _install_transport(monkeypatch, [_wrap_chat(reply)])

    with pytest.raises(p.ProposeRuntimeError, match="duplicate_json_key"):
        p.propose_from_raw(raw, vault)

    assert not list((vault / ".octopus-kb" / "proposals").glob("*.json"))
    rejections = list((vault / ".octopus-kb" / "rejections").glob("*-duplicate_json_key.json"))
    assert len(rejections) == 1
    assert set(json.loads(rejections[0].read_text(encoding="utf-8")).keys()) == {
        "reason",
        "byte_length",
        "sha256",
    }

    # Stored/cached path also rejects duplicate JSON keys.
    with pytest.raises(p.ProposeRuntimeError, match="duplicate_json_key"):
        p._validate_selected_proposal(
            vault,
            reply,
            proposal_id="d" * 64,
            raw_rel_path="raw/source.md",
            raw_sha="e" * 64,
            profile_key="default",
            model=SERVED,
            prompt_sha="f" * 64,
        )


# --- Small follow-up: prompt delimiter separation & no -1 line count ---


@pytest.mark.parametrize(
    "source_text",
    ["Authorization: Bearer", "Authorization: Basic", "Authorization: Token"],
)
def test_propose_delimiter_separation_avoids_false_hold_without_final_newline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source_text: str
) -> None:
    vault, raw = _vault(tmp_path)
    _allow_default_endpoint(monkeypatch)
    raw.write_text(source_text, encoding="utf-8")
    calls = _install_transport(monkeypatch, [_wrap_chat(_ops_only_append())])

    result = p.propose_from_raw(raw, vault)
    assert result.proposal_id
    assert len(calls) == 1


def test_propose_unverifiable_boundary_does_not_report_negative_line_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault, raw = _vault(tmp_path)
    _allow_default_endpoint(monkeypatch)
    raw.write_text("One line\n", encoding="utf-8")
    calls = _install_transport(monkeypatch, [_wrap_chat(_ops_only_append())])

    monkeypatch.setattr(
        p,
        "_check_redaction_line_preservation",
        lambda *a, **kw: (False, 1, None, True, 0),
    )
    with pytest.raises(p.ProposeDeferred) as exc_info:
        p.propose_from_raw(raw, vault)

    msg = str(exc_info.value)
    assert "-1" not in msg
    assert "boundary" in msg.lower()
    assert calls == []
