"""Trial F4 RED-first tests: per-profile send_temperature, json_mode, max_output_tokens, finish_reason=length."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import tomllib

import httpx
import jsonschema
import pytest

from octopus_kb_compound import cli, llm, propose as propose_mod
from octopus_kb_compound.config import ConfigError, load_config
from octopus_kb_compound.controls import load_budget, request_digest
from octopus_kb_compound.llm import ChatClient, ChatRequest, LLMError, LLMOutputTruncatedError
from octopus_kb_compound.propose import ProposeDeferred, ProposeRuntimeError, propose_from_raw
from octopus_kb_compound.proposals import validate_propose_response_error_paths
from tests.test_v07_trial_f1_proxy import _clear_proxy_env

REPO_ROOT = Path(__file__).resolve().parents[1]
_ACCOUNTING = {
    "byte_bounded": True,
    "per_message_overhead": 8,
    "per_request_overhead": 16,
    "image_cost": 1105,
    "max_image_dimension": 2048,
}


def _seed_vault(tmp_path: Path, profile_toml: str) -> tuple[Path, Path]:
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / "raw").mkdir(parents=True)
    (vault / ".octopus-kb").mkdir(parents=True)
    (vault / "AGENTS.md").write_text(
        '---\ntitle: "AGENTS"\ntype: note\nlang: en\nrole: schema\nlayer: wiki\nsummary: "Schema."\n---\n# Schema\n',
        encoding="utf-8",
    )
    (vault / "wiki" / "INDEX.md").write_text(
        '---\ntitle: "INDEX"\ntype: note\nlang: en\nrole: index\nlayer: wiki\nsummary: "Index."\n---\n# Index\n',
        encoding="utf-8",
    )
    (vault / "wiki" / "LOG.md").write_text(
        '---\ntitle: "LOG"\ntype: log\nlang: en\nrole: log\nlayer: wiki\nsummary: "Log."\n---\n# Log\n',
        encoding="utf-8",
    )
    raw = vault / "raw" / "source.md"
    raw.write_text(
        '---\ntitle: "Source"\ntype: raw_source\nlang: en\nrole: raw_source\nlayer: source\n---\nSynthetic trial text.\n',
        encoding="utf-8",
    )
    (vault / ".octopus-kb" / "config.toml").write_text(
        f'version = 1\n\n[llm]\ndefault_profile = "p"\n\n[llm.profiles.p]\n{profile_toml}\n',
        encoding="utf-8",
    )
    return vault, raw


def _valid_reply_json(entry: str = "2026-12-19: f4") -> str:
    return json.dumps(
        {
            "operations": [
                {
                    "op": "append_log",
                    "path": "wiki/LOG.md",
                    "entry": entry,
                    "rationale": "trial f4",
                    "confidence": 1.0,
                }
            ]
        }
    )


def _install_stub_transport(
    monkeypatch: pytest.MonkeyPatch,
    responses: list[dict],
) -> list[dict]:
    captured: list[dict] = []
    queue = list(responses)

    def _transport(method, url, headers, body, timeout):
        captured.append(json.loads(json.dumps(body)))
        resp = queue.pop(0) if len(queue) > 1 else queue[0]
        return 200, resp

    monkeypatch.setattr(llm, "_default_transport", lambda: _transport)
    return captured


def _set_policy(monkeypatch: pytest.MonkeyPatch, *, base_url: str, model: str, output_tokens: int = 200_000) -> None:
    monkeypatch.setenv(
        "OCTOPUS_KB_MODEL_POLICY",
        json.dumps(
            {
                "endpoints": [
                    {
                        "name": "p",
                        "base_url": base_url,
                        "model": model,
                        "accounting": _ACCOUNTING,
                    }
                ],
                "budget": {
                    "family": "kb.propose",
                    "calls": 32,
                    "input_tokens": 50_000_000,
                    "output_tokens": output_tokens,
                    "images": 8,
                    "gpu_seconds": 0,
                },
            }
        ),
    )


def test_f4_legacy_wire_bytes_and_retry_identity(tmp_path, monkeypatch):
    # Captured from 1ec3b6f before the trial changes, with the vault and default policy below.
    monkeypatch.delenv("OCTOPUS_KB_CONFIG", raising=False)
    monkeypatch.delenv("OCTOPUS_KB_MODEL_POLICY", raising=False)
    monkeypatch.delenv("OCTOPUS_KB_TENANT", raising=False)
    _clear_proxy_env(monkeypatch)
    vault, raw = _seed_vault(tmp_path, 'base_url = "http://localhost:11434/v1"\nmodel = "qwen2.5:7b-instruct"')
    wire = []
    replies = iter([_valid_reply_json(), "bad", _valid_reply_json(), "bad", _valid_reply_json()])

    def capture(self, request):
        wire.append(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": next(replies)}}]}, request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", capture)
    ChatClient("http://localhost:11434/v1").chat(ChatRequest(
        messages=[{"role": "user", "content": "hi"}], json_object=True, max_tokens=4000,
    ))
    assert wire[0] == (
        b'{"model":"qwen2.5:7b-instruct","messages":[{"role":"user","content":"hi"}],'
        b'"temperature":0.1,"max_tokens":4000,"response_format":{"type":"json_object"}}'
    )
    # Remove only the new instruction to exercise every original pin, including replay.
    linking = (
        "In each create_page body, link related pages in prose with [[Page Title]] wikilinks.\n"
        "Link only to pages created in this same response or listed in the catalog. Never invent a target.\n"
        "Use the exact title. Never link by title if it is ambiguous, has a .md suffix in any letter case, "
        "or contains `/`, `\\`, `#`, `|`, `[` or `]`. You may still create pages with those titles.\n"
        "Where the source supports it, link to each new page with an eligible title from at least one other new page. "
        "Do not force unrelated links.\n"
    )
    template = propose_mod._prompt_path().read_bytes()
    assert template.count(linking.encode()) == 1
    old_prompt = tmp_path / "pre-links.md"
    old_prompt.write_bytes(template.replace(linking.encode(), b""))
    with monkeypatch.context() as legacy:
        legacy.setattr(propose_mod, "_prompt_path", lambda: old_prompt)
        result = propose_from_raw(raw, vault)
        assert result.proposal_id == "380f7bccf974006585adeaba71a9529f33ffef157d8d0f1dddafbe80d9426ef2"
        assert propose_from_raw(raw, vault).replayed
    assert [hashlib.sha256(body).hexdigest() for body in wire[1:]] == [
        "7412bb71b2e3d8ed4a12761c50a2f072f53fc4c36e1cee6c404a3b3643e9ace4",
        "4f7cb15b0ca0f641070a928d7fbdc04848609f504e8179a8b0195b6bb7c2218e",
    ]
    records = vault / ".octopus-kb/interpretations/records"
    old_records = set(records.glob("*.json"))
    assert {json.loads(path.read_text())["request_digest"] for path in old_records} == {
        "b9a9e59a7ffa0bc81426b55668c1cb072107a6519bbddf5597a6643a6bf9394a",
        "a359efb533ef2dcdd9aad89709c8dba71ceb8798952360f7d3c90008e22c003a",
    }

    # The same source needs a fresh call. Both requests change only by the instruction.
    current = propose_from_raw(raw, vault)
    assert not current.replayed
    assert current.proposal_id == "5cb69aca74a3435856e158547b5b254da6c2b19d133ac0f29175164129158109"
    assert propose_from_raw(raw, vault).replayed
    added = json.dumps(linking)[1:-1].encode()
    assert [body.replace(added, b"", 1) for body in wire[3:]] == wire[1:3]
    assert [hashlib.sha256(body).hexdigest() for body in wire[3:]] == [
        "fdfd192539ea361a868dd2cd814e3a457aa583259d77028fe576afeb5c40980f",
        "0b6e881ae1e4912830e61847695541eb82a938dc77fffd1479fef5661e5bd174",
    ]
    new_records = set(records.glob("*.json")) - old_records
    assert {json.loads(path.read_text())["request_digest"] for path in new_records} == {
        "e05c4ed3f681a3d8063045a4b0f91fd64f2a9b159c0b655553e12b241f5442d7",
        "604d84e9b0197465a4fdfed401453a11811867faa67dbbf4d3d8033ba9213f9f",
    }


def test_f4_default_and_changed_request_bodies_exact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("OCTOPUS_KB_MODEL_POLICY", raising=False)

    # 1. Default profile (omitted settings) keeps the legacy fields and order.
    vault_def, raw_def = _seed_vault(
        tmp_path / "def",
        'base_url = "http://localhost:11434/v1"\nmodel = "qwen2.5:7b-instruct"',
    )
    caps_def = _install_stub_transport(
        monkeypatch,
        [
            {
                "choices": [{"message": {"content": _valid_reply_json()}, "finish_reason": "stop"}],
                "model": "qwen2.5:7b-instruct",
                "usage": {"prompt_tokens": 10, "completion_tokens": 10},
            }
        ],
    )
    res_def = propose_from_raw(raw_def, vault_def)
    assert (vault_def / res_def.path).is_file()
    assert len(caps_def) == 1
    body_def = caps_def[0]
    assert list(body_def.keys()) == ["model", "messages", "temperature", "max_tokens", "response_format"]
    assert body_def["model"] == "qwen2.5:7b-instruct"
    assert body_def["temperature"] == 0.1
    assert body_def["max_tokens"] == 4000
    assert body_def["response_format"] == {"type": "json_object"}

    # Verify stored request_digest stays identical to legacy controls.request_digest.
    records_dir = vault_def / ".octopus-kb" / "interpretations" / "records"
    winners = [
        json.loads(p.read_text(encoding="utf-8"))
        for p in records_dir.glob("*.json")
        if json.loads(p.read_text(encoding="utf-8")).get("accepted") is True
    ]
    assert len(winners) == 1
    assert winners[0]["request_digest"] == request_digest(body_def["messages"], {"type": "json_object"})

    # 2. Anthropic-style changed settings -> omits temperature & response_format, sets max_tokens=16000.
    _set_policy(monkeypatch, base_url="https://api.anthropic.com/v1", model="claude-sonnet-5-5")
    vault_ant, raw_ant = _seed_vault(
        tmp_path / "ant",
        'base_url = "https://api.anthropic.com/v1"\n'
        'model = "claude-sonnet-5-5"\n'
        "send_temperature = false\n"
        'json_mode = "none"\n'
        "max_output_tokens = 16000\n"
        "timeout = 300",
    )
    caps_ant = _install_stub_transport(
        monkeypatch,
        [
            {
                "choices": [{"message": {"content": _valid_reply_json()}, "finish_reason": "stop"}],
                "model": "claude-sonnet-5-5",
                "usage": {"prompt_tokens": 10, "completion_tokens": 10},
            }
        ],
    )
    res_ant = propose_from_raw(raw_ant, vault_ant)
    assert (vault_ant / res_ant.path).is_file()
    assert len(caps_ant) == 1
    body_ant = caps_ant[0]
    assert list(body_ant.keys()) == ["model", "messages", "max_tokens"]
    assert "temperature" not in body_ant
    assert "response_format" not in body_ant
    assert body_ant["model"] == "claude-sonnet-5-5"
    assert body_ant["max_tokens"] == 16000


def test_f4_replay_identity_separates_changed_settings_and_preserves_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("OCTOPUS_KB_MODEL_POLICY", raising=False)
    vault, raw = _seed_vault(
        tmp_path,
        'base_url = "http://localhost:11434/v1"\nmodel = "qwen2.5:7b-instruct"',
    )
    cfg_path = vault / ".octopus-kb" / "config.toml"
    caps = _install_stub_transport(
        monkeypatch,
        [
            {
                "choices": [{"message": {"content": _valid_reply_json("2026-12-19: run")}, "finish_reason": "stop"}],
                "model": "qwen2.5:7b-instruct",
                "usage": {"prompt_tokens": 10, "completion_tokens": 10},
            }
        ],
    )

    # Run 1: implicit defaults.
    r_default = propose_from_raw(raw, vault)
    assert r_default.replayed is False
    assert len(caps) == 1

    # Run 2: explicit defaults -> replays saved reply with identical proposal_id and 0 sends.
    cfg_path.write_text(
        'version = 1\n\n[llm]\ndefault_profile = "p"\n\n[llm.profiles.p]\n'
        'base_url = "http://localhost:11434/v1"\nmodel = "qwen2.5:7b-instruct"\n'
        'send_temperature = true\njson_mode = "json_object"\nmax_output_tokens = 4000\n',
        encoding="utf-8",
    )
    r_explicit_default = propose_from_raw(raw, vault)
    assert r_explicit_default.replayed is True
    assert r_explicit_default.proposal_id == r_default.proposal_id
    assert len(caps) == 1

    # Run 3: each changed setting produces a distinct key/proposal_id (no cross-reuse),
    # and repeating the exact same changed setting DOES replay.
    seen_ids = {r_default.proposal_id}
    variants = [
        "send_temperature = false",
        'json_mode = "none"',
        "max_output_tokens = 8000",
        'send_temperature = false\njson_mode = "none"\nmax_output_tokens = 16000',
    ]
    expected_sends = 1
    for snippet in variants:
        cfg_path.write_text(
            'version = 1\n\n[llm]\ndefault_profile = "p"\n\n[llm.profiles.p]\n'
            f'base_url = "http://localhost:11434/v1"\nmodel = "qwen2.5:7b-instruct"\n{snippet}\n',
            encoding="utf-8",
        )
        r_new = propose_from_raw(raw, vault)
        expected_sends += 1
        assert r_new.replayed is False, snippet
        assert len(caps) == expected_sends, snippet
        assert r_new.proposal_id not in seen_ids, snippet
        seen_ids.add(r_new.proposal_id)

        r_repeat = propose_from_raw(raw, vault)
        assert r_repeat.replayed is True, snippet
        assert r_repeat.proposal_id == r_new.proposal_id
        assert len(caps) == expected_sends, snippet


def test_f4_json_mode_none_stays_strict_and_never_strips_markdown_fences(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("OCTOPUS_KB_MODEL_POLICY", raising=False)
    vault, raw = _seed_vault(
        tmp_path,
        'base_url = "http://localhost:11434/v1"\nmodel = "qwen2.5:7b-instruct"\njson_mode = "none"',
    )
    fenced = f"```json\n{_valid_reply_json()}\n```"
    caps = _install_stub_transport(
        monkeypatch,
        [
            {
                "choices": [{"message": {"content": fenced}, "finish_reason": "stop"}],
                "model": "qwen2.5:7b-instruct",
                "usage": {"prompt_tokens": 10, "completion_tokens": 10},
            }
        ],
    )
    with pytest.raises(ProposeRuntimeError, match="non-JSON"):
        propose_from_raw(raw, vault)
    assert len(caps) == 2  # initial + 1 schema reminder retry, never strips fences
    assert all("response_format" not in c for c in caps)
    assert not list((vault / ".octopus-kb" / "proposals").glob("*.json"))

    # Unknown top-level field is still refused in json_mode="none".
    valid = json.loads(_valid_reply_json())
    assert not validate_propose_response_error_paths(valid)
    bad_extra = json.dumps({**valid, "unexpected_field": True})
    _install_stub_transport(
        monkeypatch,
        [
            {
                "choices": [{"message": {"content": bad_extra}, "finish_reason": "stop"}],
                "model": "qwen2.5:7b-instruct",
                "usage": {"prompt_tokens": 10, "completion_tokens": 10},
            }
        ],
    )
    with pytest.raises(ProposeRuntimeError, match="schema invalid"):
        propose_from_raw(raw, vault)


def test_f4_finish_reason_length_still_rejects_active_credential_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    secret = "sk-ant-synthetic-canary-99999999"
    monkeypatch.setenv("F4_TEST_KEY", secret)
    _set_policy(monkeypatch, base_url="https://api.anthropic.com/v1", model="claude-sonnet-5-5")
    vault, raw = _seed_vault(
        tmp_path,
        'base_url = "https://api.anthropic.com/v1"\n'
        'model = "claude-sonnet-5-5"\n'
        'api_key_env = "F4_TEST_KEY"\n'
        'send_temperature = false\n'
        'json_mode = "none"\n'
        "max_output_tokens = 16000",
    )
    _install_stub_transport(
        monkeypatch,
        [
            {
                "choices": [{"message": {"content": f'{{"operations": ["{secret}'}, "finish_reason": "length"}],
                "model": "claude-sonnet-5-5",
                "usage": {"prompt_tokens": 10, "completion_tokens": 16000},
            }
        ],
    )
    with pytest.raises(ProposeRuntimeError, match="model_output_contains_credential"):
        propose_from_raw(raw, vault)


@pytest.mark.parametrize(
    "json_mode,content",
    [
        ("json_object", '{"operations": [{"op": "create_page", "path": "wiki/a.md"'),
        ("none", '{"operations": [{"op": "create_page", "path": "wiki/a.md"'),
        ("none", _valid_reply_json()),
    ],
)
def test_f4_finish_reason_length_reports_one_line_cutoff_and_raise_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, json_mode: str, content: str
):
    monkeypatch.delenv("OCTOPUS_KB_MODEL_POLICY", raising=False)
    vault, raw = _seed_vault(
        tmp_path,
        'base_url = "http://localhost:11434/v1"\n'
        'model = "qwen2.5:7b-instruct"\n'
        f'json_mode = "{json_mode}"\n'
        "max_output_tokens = 4321",
    )
    caps = _install_stub_transport(
        monkeypatch,
        [
            {
                "choices": [{"message": {"content": content}, "finish_reason": "length"}],
                "model": "qwen2.5:7b-instruct",
                "usage": {"prompt_tokens": 10, "completion_tokens": 4321},
            }
        ],
    )

    rc = cli.main(["propose", str(raw), "--vault", str(vault)])
    captured = capsys.readouterr()
    assert rc == 1
    assert len(caps) == 1, "cut-off reply must not be retried"
    lines = [line for line in captured.err.splitlines() if line.strip()]
    assert len(lines) == 1, captured.err
    err_line = lines[0]
    assert "max_output_tokens" in err_line
    assert "4321" in err_line
    assert "config.toml" in err_line
    assert not list((vault / ".octopus-kb" / "proposals").glob("*.json"))


def test_f4_max_output_tokens_drives_budget_reservation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _set_policy(
        monkeypatch,
        base_url="http://localhost:11434/v1",
        model="qwen2.5:7b-instruct",
        output_tokens=8000,
    )
    vault, raw = _seed_vault(
        tmp_path,
        'base_url = "http://localhost:11434/v1"\n'
        'model = "qwen2.5:7b-instruct"\n'
        "max_output_tokens = 16000",
    )
    caps = _install_stub_transport(
        monkeypatch,
        [
            {
                "choices": [{"message": {"content": _valid_reply_json()}, "finish_reason": "stop"}],
                "model": "qwen2.5:7b-instruct",
                "usage": {"prompt_tokens": 10, "completion_tokens": 10},
            }
        ],
    )
    with pytest.raises(ProposeDeferred) as caught:
        propose_from_raw(raw, vault)
    assert caught.value.reason == "oversized_prompt"
    assert len(caps) == 0


@pytest.mark.parametrize(
    "bad_line",
    [
        'send_temperature = "false"',
        "send_temperature = 1",
        "send_temperature = 0",
        'json_mode = "json_schema"',
        'json_mode = "JSON_OBJECT"',
        'json_mode = ""',
        "json_mode = false",
        "json_mode = 1",
        "max_output_tokens = true",
        "max_output_tokens = false",
        "max_output_tokens = 0",
        "max_output_tokens = -5",
        'max_output_tokens = "4000"',
        "max_output_tokens = 4000.5",
    ],
)
def test_f4_invalid_profile_settings_refused_with_one_line_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, bad_line: str
):
    monkeypatch.delenv("OCTOPUS_KB_MODEL_POLICY", raising=False)
    vault, raw = _seed_vault(
        tmp_path,
        f'base_url = "http://localhost:11434/v1"\nmodel = "qwen2.5:7b-instruct"\n{bad_line}',
    )
    with pytest.raises(ConfigError) as caught:
        load_config(vault)
    msg = str(caught.value)
    assert msg and "\n" not in msg and "\r" not in msg

    rc = cli.main(["propose", str(raw), "--vault", str(vault)])
    captured = capsys.readouterr()
    assert rc == 2
    lines = [line for line in captured.err.splitlines() if line.strip()]
    assert len(lines) == 1, captured.err
    assert "Traceback" not in captured.err


def test_f4_readme_cloud_strong_and_config_schema_match():
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    for needle in (
        "claude-sonnet-5-5",
        "send_temperature = false",
        'json_mode = "none"',
        "max_output_tokens = 16000",
        "timeout = 300",
        "https://api.anthropic.com/v1",
        "deepseek-flash",
        "https://api.deepseek.com/v1",
    ):
        assert needle in readme, f"README missing {needle!r}"
    assert "deepseek-chat" not in readme

    schema = json.loads((REPO_ROOT / "schemas" / "config" / "v1.json").read_text(encoding="utf-8"))
    toml_match = re.search(r"```toml\n(.*?)\n```", readme, re.S)
    assert toml_match, "README missing config.toml code block"
    parsed_toml = tomllib.loads(toml_match.group(1))
    jsonschema.validate(parsed_toml, schema)

    cheap = parsed_toml["llm"]["profiles"]["cloud-cheap"]
    assert cheap["base_url"] == "https://api.deepseek.com/v1"
    assert cheap["model"] == "deepseek-flash"
    assert cheap["api_key_env"] == "DEEPSEEK_API_KEY"
    assert cheap["max_output_tokens"] == 32000
    assert cheap["timeout"] == 300
    assert "send_temperature" not in cheap
    assert "json_mode" not in cheap

    policy_match = re.search(r"export OCTOPUS_KB_MODEL_POLICY='(\{.*?\})'", readme, re.S)
    assert policy_match, "README missing OCTOPUS_KB_MODEL_POLICY example"
    policy_doc = json.loads(policy_match.group(1))
    endpoints_by_name = {ep["name"]: ep for ep in policy_doc["endpoints"]}
    default = parsed_toml["llm"]["default_profile"]
    for key in ("base_url", "model"):
        assert endpoints_by_name[default][key] == parsed_toml["llm"]["profiles"][default][key]
    assert endpoints_by_name["cloud-cheap"]["base_url"] == "https://api.deepseek.com/v1"
    assert endpoints_by_name["cloud-cheap"]["model"] == "deepseek-flash"
    assert endpoints_by_name["cloud-strong"]["base_url"] == "https://api.anthropic.com/v1"
    assert endpoints_by_name["cloud-strong"]["model"] == "claude-sonnet-5-5"


@pytest.mark.parametrize(
    "message",
    [
        {"role": "assistant", "content": None},
        {"role": "assistant"},
    ],
)
@pytest.mark.parametrize("json_object", [True, False])
def test_f4_t1_client_finish_reason_length_null_or_missing_content_matches_empty_text(
    message: dict, json_object: bool
):
    def _run(msg: dict) -> LLMOutputTruncatedError:
        def _transport(method, url, headers, body, timeout):
            return 200, {
                "choices": [{"message": msg, "finish_reason": "length"}],
                "model": "deepseek-flash",
                "usage": {"prompt_tokens": 123, "completion_tokens": 4000},
            }

        client = ChatClient(
            base_url="http://localhost:11434/v1",
            default_model="deepseek-flash",
            transport=_transport,
        )
        with pytest.raises(LLMOutputTruncatedError) as caught:
            client.chat(
                ChatRequest(
                    messages=[{"role": "user", "content": "hi"}],
                    json_object=json_object,
                    max_tokens=4000,
                )
            )
        return caught.value

    empty_err = _run({"role": "assistant", "content": ""})
    null_err = _run(message)
    assert str(null_err) == str(empty_err)
    assert null_err.status_code == empty_err.status_code == 200
    assert null_err.content_type == empty_err.content_type == "application/json"
    assert null_err.body_length == empty_err.body_length == 0
    assert null_err.body_sha256 == empty_err.body_sha256
    assert null_err.max_tokens == empty_err.max_tokens == 4000
    assert null_err.input_tokens == 123
    assert null_err.output_tokens == 4000


@pytest.mark.parametrize(
    "choice",
    [
        {"message": {"role": "assistant", "content": None}, "finish_reason": "stop"},
        {"message": {"role": "assistant", "content": None}, "finish_reason": "tool_calls"},
        {"message": {"role": "assistant", "content": None}, "finish_reason": None},
        {"message": {"role": "assistant", "content": None}},
        {"message": {"role": "assistant"}, "finish_reason": "stop"},
    ],
)
def test_f4_t1_client_null_or_missing_content_other_finish_reason_keeps_existing_error(choice: dict):
    client = ChatClient(
        base_url="http://localhost:11434/v1",
        default_model="m",
        transport=lambda method, url, headers, body, timeout: (
            200,
            {"choices": [choice], "model": "m", "usage": {}},
        ),
    )
    with pytest.raises(LLMError, match="content is null") as caught:
        client.chat(ChatRequest(messages=[{"role": "user", "content": "hi"}], json_object=True))
    assert not isinstance(caught.value, LLMOutputTruncatedError)


@pytest.mark.parametrize("bad_content", [123, ["chunk"], {"k": "v"}])
def test_f4_t1_client_non_string_content_with_length_keeps_non_string_error(bad_content):
    client = ChatClient(
        base_url="http://localhost:11434/v1",
        default_model="m",
        transport=lambda method, url, headers, body, timeout: (
            200,
            {
                "choices": [{"message": {"role": "assistant", "content": bad_content}, "finish_reason": "length"}],
                "model": "m",
                "usage": {},
            },
        ),
    )
    with pytest.raises(LLMError, match="non-string content") as caught:
        client.chat(ChatRequest(messages=[{"role": "user", "content": "hi"}]))
    assert not isinstance(caught.value, LLMOutputTruncatedError)


@pytest.mark.parametrize("bad_model", [None, "", "invalid model name"])
def test_f4_t1_client_invalid_served_model_with_length_and_null_content_stays_invalid(bad_model):
    client = ChatClient(
        base_url="http://localhost:11434/v1",
        default_model="m",
        transport=lambda method, url, headers, body, timeout: (
            200,
            {
                "choices": [{"message": {"role": "assistant", "content": None}, "finish_reason": "length"}],
                "model": bad_model,
                "usage": {"prompt_tokens": 10, "completion_tokens": 4000},
            },
        ),
    )
    with pytest.raises(LLMError, match="served_model_invalid") as caught:
        client.chat(ChatRequest(messages=[{"role": "user", "content": "hi"}]))
    assert not isinstance(caught.value, LLMOutputTruncatedError)


@pytest.mark.parametrize(
    "message",
    [
        {"role": "assistant", "content": None},
        {"role": "assistant"},
    ],
)
def test_f4_t1_propose_finish_reason_length_null_content_exits_1_settles_budget_and_publishes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, message: dict
):
    monkeypatch.delenv("OCTOPUS_KB_MODEL_POLICY", raising=False)
    vault, raw = _seed_vault(
        tmp_path,
        'base_url = "http://localhost:11434/v1"\n'
        'model = "qwen2.5:7b-instruct"\n'
        "max_output_tokens = 4321",
    )
    caps = _install_stub_transport(
        monkeypatch,
        [
            {
                "choices": [{"message": message, "finish_reason": "length"}],
                "model": "qwen2.5:7b-instruct",
                "usage": {"prompt_tokens": 250, "completion_tokens": 4300},
            }
        ],
    )

    budgets: list = []

    def spy_load_budget():
        b = load_budget()
        budgets.append(b)
        return b

    monkeypatch.setattr(propose_mod, "load_budget", spy_load_budget)

    rc = cli.main(["propose", str(raw), "--vault", str(vault)])
    captured = capsys.readouterr()

    assert rc == 1
    assert len(caps) == 1, "must not retry when cut off at max_output_tokens"
    lines = [line for line in captured.err.splitlines() if line.strip()]
    assert len(lines) == 1, captured.err
    err_line = lines[0]
    assert "max_output_tokens" in err_line
    assert "4321" in err_line
    assert "[llm.profiles.p]" in err_line
    assert "config.toml" in err_line

    # Nothing published: no proposals, no interpretation records or indexes.
    assert not list((vault / ".octopus-kb" / "proposals").glob("*.json"))
    assert not list((vault / ".octopus-kb" / "interpretations" / "records").glob("*.json"))
    assert not list((vault / ".octopus-kb" / "interpretations" / "index").glob("*.json"))

    # Observed token usage settled on the RunBudget (distinct from the reserved 4321 allowance).
    assert len(budgets) == 1
    assert budgets[0].used.calls == 1
    assert budgets[0].used.input_tokens == 250
    assert budgets[0].used.output_tokens == 4300
    assert budgets[0].blocked is False


@pytest.mark.parametrize("bad", [-1, True, False, 1.0, 1.5, "3", "bad", [], {}, None])
def test_malformed_usage_is_unknown_and_does_not_break_valid_content(bad):
    data = {"choices": [{"message": {"content": "ok"}}], "usage": {"prompt_tokens": bad, "completion_tokens": bad}}
    response = ChatClient("http://localhost/v1", transport=lambda *args: (200, data)).chat(ChatRequest(messages=[]))
    assert response.content == "ok"
    assert response.input_tokens is None and response.output_tokens is None


def test_invalid_json_error_carries_valid_usage_including_zero():
    data = {"choices": [{"message": {"content": "bad"}}], "usage": {"prompt_tokens": 0, "completion_tokens": 10}}
    client = ChatClient("http://localhost/v1", transport=lambda *args: (200, data))
    with pytest.raises(llm.LLMInvalidOutputError) as caught:
        client.chat(ChatRequest(messages=[], json_object=True))
    assert (caught.value.input_tokens, caught.value.output_tokens) == (0, 10)


def test_invalid_counter_on_output_error_cannot_reduce_budget():
    error = llm.LLMInvalidOutputError("bad reply", input_tokens=-1, output_tokens=0)
    reserved = propose_mod.Reservation(calls=1, input_tokens=90, output_tokens=500)
    observed = propose_mod._observed_usage(error, reserved)
    assert (observed.input_tokens, observed.output_tokens) == (90, 0)


@pytest.mark.parametrize("mode", ["json_object", "none"])
@pytest.mark.parametrize("reported,limit,expected_calls,used", [
    (8001, 16000, 1, 8001), (10, 8010, 2, 15), (-1, 8000, 1, 8000), (True, 8001, 1, 8000),
])
def test_invalid_json_usage_controls_schema_retry(tmp_path, monkeypatch, mode, reported, limit, expected_calls, used):
    _set_policy(monkeypatch, base_url="http://localhost:11434/v1", model="m", output_tokens=limit)
    vault, raw = _seed_vault(
        tmp_path,
        'base_url = "http://localhost:11434/v1"\nmodel = "m"\n'
        f'json_mode = "{mode}"\nmax_output_tokens = 8000',
    )
    budget = load_budget()
    monkeypatch.setattr(propose_mod, "load_budget", lambda: budget)
    calls = _install_stub_transport(monkeypatch, [
        {"choices": [{"message": {"content": "bad"}}], "usage": {"prompt_tokens": 20, "completion_tokens": reported}},
        {"choices": [{"message": {"content": _valid_reply_json()}}], "usage": {"prompt_tokens": 7, "completion_tokens": 5}},
    ])
    if expected_calls == 1:
        with pytest.raises(ProposeDeferred):
            propose_from_raw(raw, vault)
        assert not list((vault / ".octopus-kb/proposals").glob("*.json"))
    else:
        assert (vault / propose_from_raw(raw, vault).path).is_file()
    assert len(calls) == budget.used.calls == expected_calls
    assert budget.used.input_tokens == (20 if expected_calls == 1 else 27)
    assert budget.used.output_tokens == used
    assert budget.blocked is (reported == 8001)


@pytest.mark.parametrize("model,expected", [("m", "cut off"), ("served-v2", "served_model_mismatch")])
def test_cutoff_checks_served_model_and_keeps_unknown_reservation(tmp_path, monkeypatch, model, expected):
    _set_policy(monkeypatch, base_url="http://localhost:11434/v1", model="m")
    vault, raw = _seed_vault(tmp_path, 'base_url = "http://localhost:11434/v1"\nmodel = "m"')
    budget = load_budget()
    monkeypatch.setattr(propose_mod, "load_budget", lambda: budget)
    calls = _install_stub_transport(monkeypatch, [{
        "choices": [{"message": {"content": None}, "finish_reason": "length"}], "model": model,
        "usage": {"prompt_tokens": 15, "completion_tokens": -5},
    }])
    with pytest.raises(ProposeRuntimeError, match=expected) as caught:
        propose_from_raw(raw, vault)
    if model != "m":
        assert "served-v2" in str(caught.value) and "cut off" not in str(caught.value)
    assert len(calls) == 1
    assert (budget.used.input_tokens, budget.used.output_tokens) == (15, 4000)
    assert not list((vault / ".octopus-kb/interpretations/records").glob("*.json"))


@pytest.mark.parametrize("reason,content", [
    ("length", "\ud800"), ("stop", "\udfff"), ("stop", _valid_reply_json("\ud800")),
])
def test_unpaired_surrogate_in_reply_is_one_line_error(tmp_path, monkeypatch, capsys, reason, content):
    monkeypatch.delenv("OCTOPUS_KB_MODEL_POLICY", raising=False)
    vault, raw = _seed_vault(tmp_path, 'base_url = "http://localhost:11434/v1"\nmodel = "qwen2.5:7b-instruct"')
    calls = _install_stub_transport(monkeypatch, [{
        "choices": [{"message": {"content": content}, "finish_reason": reason}],
    }])
    assert cli.main(["propose", str(raw), "--vault", str(vault)]) == 1
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1 and "UnicodeEncodeError" not in err
    assert len(calls) == 1 and not list((vault / ".octopus-kb/proposals").glob("*.json"))


def test_redirect_cannot_supply_a_completion(tmp_path, monkeypatch):
    monkeypatch.delenv("OCTOPUS_KB_MODEL_POLICY", raising=False)
    vault, raw = _seed_vault(tmp_path, 'base_url = "http://localhost:11434/v1"\nmodel = "qwen2.5:7b-instruct"')
    sends = []

    def redirect(*args):
        sends.append(1)
        return 307, {"choices": [{"message": {"content": _valid_reply_json()}}]}

    monkeypatch.setattr(llm, "_default_transport", lambda: redirect)
    with pytest.raises(ProposeRuntimeError, match="307"):
        propose_from_raw(raw, vault)
    assert len(sends) == 1 and not list((vault / ".octopus-kb/proposals").glob("*.json"))


@pytest.mark.parametrize("body", [{"error": "\ud800"}, llm._NonJsonBody("\ud800", "text/plain")])
def test_http_error_with_surrogate_is_printable(body):
    client = ChatClient("http://localhost/v1", transport=lambda *args: (400, body))
    with pytest.raises(LLMError) as caught:
        client.chat(ChatRequest(messages=[]))
    assert caught.value.status_code == 400
    assert len(str(caught.value).encode("utf-8").splitlines()) == 1
