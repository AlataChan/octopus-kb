"""Tier B micro-round (M1-M5) regression tests."""

from __future__ import annotations

import hashlib
import io
import json
import logging
from pathlib import Path

import pytest

from octopus_kb_compound import cli, controls, llm, propose as pr
from octopus_kb_compound.proposals import ValidateInputError
from octopus_kb_mcp import cli as mcp_cli
from octopus_kb_mcp import tools as mcp_tools
from tests.test_apply import _append_log_proposal, _seed, _write_proposal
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
        '[llm.profiles.test]\napi_key_env = "TEST_R4_MICRO_KEY"\n'
        f"base_url = {json.dumps(endpoint)}\n"
        f"model = {json.dumps(model)}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OCTOPUS_KB_CONFIG", str(cfg))
    monkeypatch.setenv("TEST_R4_MICRO_KEY", api_key)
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


def _snap(vault: Path) -> dict[str, bytes]:
    return {p.relative_to(vault).as_posix(): p.read_bytes() for p in sorted(vault.rglob("*")) if p.is_file()}


def _encoded_proposal_response(secret: str, how: str) -> dict:
    envelope = json.loads(_proposal("unused"))
    proposal = json.loads(envelope["choices"][0]["message"]["content"])
    if how == "key_unicode":
        proposal["operations"][0]["extra"] = {secret: "clean"}
    else:
        proposal["operations"][0].update(entry=f"Reference {secret}", confidence=0.5)
    raw_content = json.dumps(proposal)
    if how == "slash":
        raw_content = raw_content.replace("/", r"\/")
    elif how in ("unicode", "key_unicode"):
        escaped = f"\\u{ord(secret[0]):04x}" + secret[1:]
        raw_content = raw_content.replace(secret, escaped)
    assert (secret in raw_content) == (how == "literal")
    envelope["choices"][0]["message"]["content"] = raw_content
    return envelope


# --- M1: Single decoded active-credential gate (live, replay, late winner) + late-winner schema validation ---


def test_m1_assert_no_active_secret_walks_raw_and_decoded_keys_and_values():
    secret = OPAQUE_KEY + "/segment"
    with controls.secret_scope((secret,)):
        # Raw match
        with pytest.raises(controls.ActiveSecretLeakError, match="model_output_contains_credential"):
            controls.assert_no_active_secret(f"raw {secret}", None)
        # Decoded slash-escaped value match
        escaped_slash = json.dumps({"nested": [{"v": secret}]}).replace("/", r"\/")
        assert secret not in escaped_slash
        with pytest.raises(controls.ActiveSecretLeakError, match="model_output_contains_credential"):
            controls.assert_no_active_secret(escaped_slash, json.loads(escaped_slash))
        # Decoded unicode-escaped JSON key match
        escaped_key = json.dumps({secret: ["clean"]}).replace(secret, f"\\u{ord(secret[0]):04x}" + secret[1:])
        assert secret not in escaped_key
        with pytest.raises(controls.ActiveSecretLeakError, match="model_output_contains_credential"):
            controls.assert_no_active_secret(escaped_key, json.loads(escaped_key))
        # Top-level string
        with pytest.raises(controls.ActiveSecretLeakError, match="model_output_contains_credential"):
            controls.assert_no_active_secret("clean", secret)
        # Clean cyclic structure terminates without error
        cyclic: list = []
        cyclic.append(cyclic)
        controls.assert_no_active_secret("clean", {"a": cyclic})

    # Short (<8) secrets ignored
    with controls.secret_scope(("short77",)):
        controls.assert_no_active_secret("short77", {"short77": "short77"})


@pytest.mark.parametrize("via", ["cli", "mcp", "wrapper", "library"])
@pytest.mark.parametrize("how", ["slash", "unicode", "key_unicode"])
def test_m1_decoded_credential_rejected_before_publish_all_paths(tmp_path, monkeypatch, capsys, via, how):
    vault, raw = _vault(tmp_path)
    secret = OPAQUE_KEY + ("/segment" if how == "slash" else "")
    _configure(tmp_path, monkeypatch, REMOTE, api_key=secret)
    wiki_before = _snap(vault / "wiki")
    captured_raw: list[str] = []

    def stub(method, url, headers, body, timeout):
        resp = _encoded_proposal_response(headers["Authorization"].split(" ", 1)[1], how)
        captured_raw.append(resp["choices"][0]["message"]["content"])
        return 200, resp

    monkeypatch.setattr(llm, "_default_transport", lambda: stub)

    if via == "library":
        with pytest.raises(pr.ProposeRuntimeError, match="model_output_contains_credential") as exc:
            pr.propose_from_raw(raw, vault)
        assert secret not in str(exc.value)
    elif via == "mcp":
        with pytest.raises(pr.ProposeRuntimeError, match="model_output_contains_credential") as exc:
            mcp_tools.propose(vault, str(raw))
        assert secret not in str(exc.value)
    elif via == "cli":
        assert cli.main(["propose", str(raw), "--vault", str(vault), "--json"]) == 1
        err = capsys.readouterr().err
        assert "model_output_contains_credential" in err
        assert secret not in err
    else:
        assert mcp_cli.main(["propose", "--vault", str(vault), "--raw-path", str(raw)]) == 1
        err = capsys.readouterr().err
        assert "model_output_contains_credential" in err
        assert secret not in err

    for subdir in ("proposals", "inbox", "interpretations", "audit"):
        d = vault / ".octopus-kb" / subdir
        assert not d.exists() or list(d.rglob("*.json")) == [], f"unexpected files in {subdir}"
    assert _snap(vault / "wiki") == wiki_before
    assert _files_containing(vault, secret) == []

    rej_files = list((vault / ".octopus-kb" / "rejections").glob("*-model_output_contains_credential.json"))
    assert len(rej_files) == 1
    rej = json.loads(rej_files[0].read_text(encoding="utf-8"))
    raw_bytes = captured_raw[0].encode("utf-8")
    assert rej == {
        "reason": "model_output_contains_credential",
        "byte_length": len(raw_bytes),
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
    }


@pytest.mark.parametrize("how", ["literal", "slash", "unicode"])
def test_m1_cached_replay_with_encoded_credential_rejected_without_copy(tmp_path, monkeypatch, how):
    vault, raw = _vault(tmp_path)
    secret = OPAQUE_KEY + ("/segment" if how == "slash" else "")
    _configure(tmp_path, monkeypatch, REMOTE, api_key=secret)
    poisoned = _encoded_proposal_response(secret, how)["choices"][0]["message"]["content"]

    # Intercept first lookup to seed a pre-existing poisoned store record for the exact key.
    orig_lookup = pr.InterpretationStore.lookup
    seeded = {"done": False}
    preexisting_interp_snap: dict[str, bytes] = {}

    def seed_on_lookup(self, key):
        if not seeded["done"]:
            seeded["done"] = True
            self.publish(key, poisoned, served_model=MODEL)
            preexisting_interp_snap.update(_snap(vault / ".octopus-kb" / "interpretations"))
        return orig_lookup(self, key)

    monkeypatch.setattr(pr.InterpretationStore, "lookup", seed_on_lookup)
    calls = _install_transport(monkeypatch, [_proposal("unused")])

    with pytest.raises(pr.ProposeRuntimeError, match="model_output_contains_credential"):
        pr.propose_from_raw(raw, vault)

    assert calls == []
    for subdir in ("proposals", "inbox", "audit"):
        d = vault / ".octopus-kb" / subdir
        assert not d.exists() or list(d.rglob("*.json")) == []
    assert _snap(vault / ".octopus-kb" / "interpretations") == preexisting_interp_snap
    rej_files = list((vault / ".octopus-kb" / "rejections").glob("*-model_output_contains_credential.json"))
    assert len(rej_files) == 1
    rej = json.loads(rej_files[0].read_text(encoding="utf-8"))
    raw_bytes = poisoned.encode("utf-8")
    assert rej == {
        "reason": "model_output_contains_credential",
        "byte_length": len(raw_bytes),
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
    }


@pytest.mark.parametrize("how", ["literal", "slash", "unicode"])
def test_m1_late_winner_with_credential_rejected_without_copy(tmp_path, monkeypatch, how):
    vault, raw = _vault(tmp_path)
    secret = OPAQUE_KEY + ("/segment" if how == "slash" else "")
    _configure(tmp_path, monkeypatch, REMOTE, api_key=secret)
    keys: list[str] = []
    orig_lookup = pr.InterpretationStore.lookup

    def capture(self, key):
        keys.append(key)
        return orig_lookup(self, key)

    monkeypatch.setattr(pr.InterpretationStore, "lookup", capture)
    alt = _encoded_proposal_response(secret, how)["choices"][0]["message"]["content"]
    preexisting_interp_snap: dict[str, bytes] = {}
    transport_calls = 0

    def stub(method, url, headers, body, timeout):
        nonlocal transport_calls
        transport_calls += 1
        pr.InterpretationStore(vault).publish(keys[0], alt, served_model=MODEL)
        preexisting_interp_snap.update(_snap(vault / ".octopus-kb" / "interpretations"))
        return 200, json.loads(_proposal("unused"))

    monkeypatch.setattr(llm, "_default_transport", lambda: stub)

    # First call: late winner rejected, no proposal/inbox/new interpretation record written.
    with pytest.raises(pr.ProposeRuntimeError, match="model_output_contains_credential"):
        mcp_tools.propose(vault, str(raw))

    assert transport_calls == 1
    for subdir in ("proposals", "inbox", "audit"):
        d = vault / ".octopus-kb" / subdir
        assert not d.exists() or list(d.rglob("*.json")) == []
    assert _snap(vault / ".octopus-kb" / "interpretations") == preexisting_interp_snap

    rej_files = sorted((vault / ".octopus-kb" / "rejections").glob("*-model_output_contains_credential.json"))
    assert len(rej_files) == 1
    raw_alt = alt.encode("utf-8")
    assert json.loads(rej_files[0].read_text(encoding="utf-8")) == {
        "reason": "model_output_contains_credential",
        "byte_length": len(raw_alt),
        "sha256": hashlib.sha256(raw_alt).hexdigest(),
    }

    # Second call: hits early replay on the same key and is also rejected with zero transport calls.
    with pytest.raises(pr.ProposeRuntimeError, match="model_output_contains_credential"):
        mcp_tools.propose(vault, str(raw))

    assert transport_calls == 1
    assert keys[0] == keys[1]
    assert _snap(vault / ".octopus-kb" / "interpretations") == preexisting_interp_snap
    for subdir in ("proposals", "inbox", "audit"):
        d = vault / ".octopus-kb" / subdir
        assert not d.exists() or list(d.rglob("*.json")) == []


@pytest.mark.parametrize(
    "bad_winner,expected_paths",
    [
        (json.dumps(["not-a-dict"]), [""]),
        (json.dumps({"operations": "not-a-list"}), None),
        ("{corrupt-json", [""]),
    ],
)
def test_m1_late_winner_invalid_schema_rejected(tmp_path, monkeypatch, bad_winner, expected_paths):
    vault, raw = _vault(tmp_path)
    _configure(tmp_path, monkeypatch, REMOTE)
    keys: list[str] = []
    orig_lookup = pr.InterpretationStore.lookup

    def capture(self, key):
        keys.append(key)
        return orig_lookup(self, key)

    monkeypatch.setattr(pr.InterpretationStore, "lookup", capture)

    def stub(method, url, headers, body, timeout):
        pr.InterpretationStore(vault).publish(keys[0], bad_winner, served_model=MODEL)
        return 200, json.loads(_proposal("unused"))

    monkeypatch.setattr(llm, "_default_transport", lambda: stub)

    with pytest.raises(pr.ProposeRuntimeError, match="proposal schema invalid"):
        pr.propose_from_raw(raw, vault)

    proposals_dir = vault / ".octopus-kb" / "proposals"
    assert not proposals_dir.exists() or list(proposals_dir.glob("*.json")) == []
    rej_files = list((vault / ".octopus-kb" / "rejections").glob("*-schema_invalid.json"))
    assert len(rej_files) == 1
    rej = json.loads(rej_files[0].read_text(encoding="utf-8"))
    assert rej["reason"] == "schema_invalid"
    if expected_paths is not None:
        assert rej["error_paths"] == expected_paths
    else:
        assert rej["error_paths"]


@pytest.mark.parametrize("json_object", [True, False])
@pytest.mark.parametrize("how", ["slash", "unicode"])
def test_m1_direct_chat_client_rejects_encoded_credential(json_object, how):
    secret = OPAQUE_KEY + ("/segment" if how == "slash" else "")
    resp = _encoded_proposal_response(secret, how)
    raw_content = resp["choices"][0]["message"]["content"]

    client = llm.ChatClient(REMOTE, api_key=secret, default_model=MODEL, transport=lambda *a: (200, resp))
    with pytest.raises(llm.LLMCredentialLeakError, match="model_output_contains_credential") as err:
        client.chat(llm.ChatRequest(messages=[{"role": "user", "content": "hi"}], json_object=json_object))
    assert secret not in str(err.value)
    assert err.value.body_length == len(raw_content.encode("utf-8"))
    assert err.value.body_sha256 == hashlib.sha256(raw_content.encode("utf-8")).hexdigest()


# --- M2: Direct client binds secret_scope before body construction and scrubs exact active secrets in copy ---


def test_m2_direct_chat_client_scrubs_active_secrets_without_mutating_caller():
    sent: list[dict] = []
    outer_secret = "outerSyntheticScopeSecret999999"

    def stub(method, url, headers, body, timeout):
        sent.append(body)
        return 200, json.loads(_proposal("unused"))

    client = llm.ChatClient(REMOTE, api_key=OPAQUE_KEY, default_model=MODEL, transport=stub)
    orig_messages = [
        {"role": "user", "content": f"Note {OPAQUE_KEY} and {outer_secret}"},
        {"role": "user", "content": [{"type": "text", "text": f"Part {OPAQUE_KEY}"}]},
    ]
    req = llm.ChatRequest(messages=orig_messages)
    with controls.secret_scope((outer_secret,)):
        client.chat(req)

    assert len(sent) == 1
    assert OPAQUE_KEY not in json.dumps(sent[0])
    assert outer_secret not in json.dumps(sent[0])
    assert sent[0]["messages"][0]["content"] == "Note [REDACTED_SECRET] and [REDACTED_SECRET]"
    assert sent[0]["messages"][1]["content"][0]["text"] == "Part [REDACTED_SECRET]"
    # Caller's original messages were not mutated
    assert OPAQUE_KEY in orig_messages[0]["content"]
    assert outer_secret in orig_messages[0]["content"]
    assert OPAQUE_KEY in orig_messages[1]["content"][0]["text"]


# --- M3: HTTP log filter sanitizes exc_info, exc_text, and stack_info ---


@pytest.mark.parametrize("logger_name", ["httpx", "httpcore.connection"])
@pytest.mark.parametrize("kind", ["exc_info", "exc_text", "stack_info", "normal"])
def test_m3_http_log_filter_sanitizes_exception_and_stack_fields(logger_name, kind):
    log = logging.getLogger(logger_name)
    levels = {n: logging.getLogger(n).level for n in ("", *llm._HTTP_LOG_NAMES)}
    for _ in range(2):
        llm.ChatClient(REMOTE, api_key=OPAQUE_KEY)
    assert all(logging.getLogger(n).level == lvl for n, lvl in levels.items())
    assert log.filters.count(llm._HTTP_LOG_FILTER) == 1

    output = io.StringIO()
    handler = logging.StreamHandler(output)
    log.addHandler(handler)
    try:
        with controls.secret_scope((OPAQUE_KEY,)):
            try:
                raise ValueError(f"failed against {REMOTE}?deployment={OPAQUE_KEY} with {OPAQUE_KEY}")
            except ValueError as err:
                exc = (type(err), err, err.__traceback__) if kind == "exc_info" else None
                rec = log.makeRecord(logger_name, logging.ERROR, "source", 9, "request %s", (OPAQUE_KEY,), exc)
                if kind == "exc_text":
                    rec.exc_text = f"Traceback: {OPAQUE_KEY}"
                if kind == "stack_info":
                    rec.stack_info = f"Stack: {OPAQUE_KEY}"
                log.handle(rec)
                rendered = output.getvalue()
                assert OPAQUE_KEY not in rec.getMessage()
                assert OPAQUE_KEY not in rendered
                assert "[REDACTED_SECRET]" in rendered
                if kind == "exc_info":
                    assert rec.exc_info is None
                    assert rec.exc_text is not None and "ValueError" in rec.exc_text
                    assert "?<redacted>" in rendered
    finally:
        log.removeHandler(handler)


# --- M4: Explicit null, blank, or non-string served model fails closed; omitted keeps fallback ---


def test_m4_omitted_served_model_keeps_documented_fallback(tmp_path, monkeypatch):
    vault, raw = _vault(tmp_path)
    _configure(tmp_path, monkeypatch, REMOTE)
    payload = json.loads(_proposal("unused"))
    payload.pop("model", None)
    _install_transport(monkeypatch, [json.dumps(payload)])

    res = mcp_tools.propose(vault, str(raw))
    saved = json.loads((vault / res["path"]).read_text(encoding="utf-8"))
    assert saved["produced_by"]["model"] == MODEL


@pytest.mark.parametrize("bad_model", [None, "", "   ", 0, 42, True, ["m"], {"m": 1}])
def test_m4_explicit_null_blank_or_non_string_served_model_fails_closed(tmp_path, monkeypatch, bad_model):
    vault, raw = _vault(tmp_path)
    _configure(tmp_path, monkeypatch, REMOTE)
    payload = json.loads(_proposal("unused"))
    payload["model"] = bad_model
    _install_transport(monkeypatch, [json.dumps(payload)])

    with pytest.raises(pr.ProposeRuntimeError, match="served_model_invalid") as err:
        mcp_tools.propose(vault, str(raw))
    assert "OCTOPUS_KB_MODEL_POLICY=" not in str(err.value)
    proposals_dir = vault / ".octopus-kb" / "proposals"
    assert not proposals_dir.exists() or list(proposals_dir.glob("*.json")) == []


# --- M5: Approval JSON parse limits raise ValidateInputError (exit 2) ---


@pytest.mark.parametrize("op", ["validate", "review", "accept"])
def test_m5_approval_json_digit_limit_exits_2_without_vault_change(tmp_path, capsys, op):
    vault = _seed(tmp_path)
    proposal = _append_log_proposal()
    prop_file = _write_proposal(vault, proposal)
    inbox_file = vault / ".octopus-kb" / "inbox" / "p1.json"
    inbox_file.parent.mkdir(parents=True, exist_ok=True)
    inbox_file.write_text(json.dumps(proposal), encoding="utf-8")

    approval_path = tmp_path / "approval.json"
    approval_path.write_text('{"key":' + "1" * 5200 + "}", encoding="utf-8")

    with pytest.raises(ValidateInputError, match="Invalid approval JSON"):
        cli._load_approval(approval_path)

    args = ["validate", str(prop_file)] if op == "validate" else ["inbox", "--review", "p1"] + (["--accept"] if op == "accept" else [])
    before = _snap(vault)
    rc = cli.main(args + ["--vault", str(vault), "--approval", str(approval_path), "--json"])
    assert rc == 2
    assert "Invalid approval JSON" in capsys.readouterr().err
    assert _snap(vault) == before


# --- Docs: v0.7 known limitations, C5 decoded-byte wording, and accurate query-name list ---


def test_docs_query_name_rules_and_v07_known_limitations():
    repo_root = Path(__file__).resolve().parents[1]
    readme = (repo_root / "README.md").read_text(encoding="utf-8")
    changelog = (repo_root / "CHANGELOG.md").read_text(encoding="utf-8")

    # Neither document triggers enforce-mode redaction
    assert controls.scan_text(readme, "enforce") == (readme, 0)
    assert controls.scan_text(changelog, "enforce") == (changelog, 0)

    # Both README and CHANGELOG list every sensitive query token and compact suffix from code
    for text in (readme, changelog):
        for tok in controls._SENSITIVE_QUERY_TOKENS:
            assert f"`{tok}`" in text
        for suf in controls._SENSITIVE_QUERY_SUFFIXES:
            assert f"`{suf}`" in text
        assert "camelCase" in text
        assert "compacted" in text
        assert "arbitrary query-credential detection" in text

    # CHANGELOG documents C5 decoded response bytes and all four v0.7 known limitations
    sec_061 = changelog.split("## [0.6.1] - Unreleased", 1)[1].split("## [0.6.0]", 1)[0]
    assert "decoded response bytes" in sec_061
    assert "from raw wire bytes before parsing" not in sec_061
    v07_block = sec_061.split("**Documented limitations planned for v0.7:**", 1)[1].split(
        "**Scope and CLI contract notes", 1
    )[0]
    assert "trailing" in v07_block and "query" in v07_block
    assert "`sessionid`" in v07_block
    assert "terminal period" in v07_block
    assert "decoded response bytes" in v07_block
