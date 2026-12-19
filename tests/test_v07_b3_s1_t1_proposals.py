"""v0.7 batch 3 S1 (T1) tests: response schema, stamping, redaction line guard, locked replay & lineage."""

from __future__ import annotations

import copy
import hashlib
import importlib.resources as resources
import json
import multiprocessing as mp
import os
import threading
from pathlib import Path
from typing import Any

import pytest

from octopus_kb_compound import cli, controls, lineage, proposals, propose, txn
from octopus_kb_compound.apply import apply_proposal, validate_proposal_file
from tests.test_phase1c_controls import _install_transport, _vault
from tests.test_phase2a_lineage import (
    NOW,
    _activate_partial,
    _allow_default_endpoint,
    _seed_wiki,
    world,  # noqa: F401
)

REPO_ROOT = Path(__file__).resolve().parents[1]
PKG_ROOT = REPO_ROOT / "src" / "octopus_kb_compound"
LEGACY_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "v07_b3_s1" / "legacy_v061_proposal.json"
SERVED = "qwen2.5:7b-instruct"
OPAQUE_SECRET = "synthetic-opaque-api-token-849201"


def _wrap_chat(content: str | dict[str, Any], *, model: str = SERVED) -> bytes:
    body = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    return json.dumps(
        {"choices": [{"message": {"content": body}}], "model": model, "usage": {}},
        ensure_ascii=False,
    ).encode("utf-8")


def _ops_only_append(entry: str = "2026-12-19: added") -> dict[str, Any]:
    return {
        "operations": [
            {
                "op": "append_log",
                "path": "wiki/LOG.md",
                "entry": entry,
                "rationale": "log update",
                "confidence": 1.0,
            }
        ]
    }


def _ops_only_create(
    *,
    path: str = "wiki/concepts/Demo Concept.md",
    span_path: str | None = None,
    frontmatter_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    fm: dict[str, Any] = {
        "title": "Demo Concept",
        "type": "concept",
        "lang": "en",
        "role": "concept",
        "layer": "wiki",
        "summary": "Short synthetic summary.",
    }
    if frontmatter_extra:
        fm.update(frontmatter_extra)
    span: dict[str, Any] = {"start_line": 1, "end_line": 1}
    if span_path is not None:
        span["path"] = span_path
    return {
        "operations": [
            {
                "op": "create_page",
                "path": path,
                "frontmatter": fm,
                "body": "# Demo Concept\n\nBody.\n",
                "rationale": "new concept",
                "confidence": 0.9,
                "source_span": span,
            }
        ]
    }


def _race_worker(vault_str: str, raw_str: str, entry: str, barrier, out_queue) -> None:
    import octopus_kb_compound.llm as llm_mod
    from octopus_kb_compound.propose import propose_from_raw

    os.environ.pop("OCTOPUS_KB_MODEL_POLICY", None)
    os.environ.pop("OCTOPUS_KB_VAULTS", None)
    os.environ.pop("OCTOPUS_KB_CONFIG", None)

    def transport(method, url, headers, json_body, timeout):
        # Synchronize BOTH processes after the initial cache lookup miss and before entering the lock.
        barrier.wait(10)
        return 200, json.loads(_wrap_chat(_ops_only_append(entry)).decode("utf-8"))

    llm_mod._default_transport = lambda: transport
    res = propose_from_raw(Path(raw_str), Path(vault_str))
    saved_bytes = (Path(vault_str) / res.path).read_bytes()
    out_queue.put((res.proposal_id, saved_bytes))


def _crash_worker(vault_str: str, raw_str: str, stage: str, exit_code: int) -> None:
    import octopus_kb_compound.llm as llm_mod
    from octopus_kb_compound import controls as controls_mod
    from octopus_kb_compound import propose as propose_mod

    def transport(method, url, headers, json_body, timeout):
        return 200, json.loads(_wrap_chat(_ops_only_append("2026-12-19: crash-test")).decode("utf-8"))

    llm_mod._default_transport = lambda: transport

    if stage == "after_publish":
        orig_publish = controls_mod.InterpretationStore.publish

        def publish_then_exit(self, *args, **kwargs):
            result = orig_publish(self, *args, **kwargs)
            os._exit(exit_code)
            return result

        controls_mod.InterpretationStore.publish = publish_then_exit
    elif stage == "after_save":
        orig_save = propose_mod.save_proposal

        def save_then_exit(*args, **kwargs):
            result = orig_save(*args, **kwargs)
            os._exit(exit_code)
            return result

        propose_mod.save_proposal = save_then_exit
    else:
        raise AssertionError(f"unknown crash stage: {stage}")

    propose_mod.propose_from_raw(Path(raw_str), Path(vault_str))


# --- Response schema, mirrors, and prompt rules ---


def test_response_schema_packaged_and_matches_mirror():
    pkg = resources.files("octopus_kb_compound")
    packaged = pkg.joinpath("_schemas", "llm", "propose-response.json")
    mirror = REPO_ROOT / "schemas" / "llm" / "propose-response.json"
    assert packaged.is_file()
    assert mirror.is_file()
    assert packaged.read_bytes() == mirror.read_bytes()

    loader_ref = propose._response_schema_path()
    assert Path(str(loader_ref)).resolve().is_relative_to(PKG_ROOT.resolve())

    schema = json.loads(packaged.read_text(encoding="utf-8"))
    assert schema["required"] == ["operations"]
    assert schema["additionalProperties"] is False
    span_def = schema["$defs"]["source_span"]
    assert span_def["required"] == ["start_line", "end_line"]
    assert "path" in span_def["properties"]
    assert "source_span" in schema["$defs"]["create_page_op"]["required"]
    assert "source_span" in schema["$defs"]["add_alias_op"]["properties"]
    assert "source_span" not in schema["$defs"]["add_alias_op"]["required"]
    assert "source_span" not in schema["$defs"]["append_log_op"]["properties"]

    # proposal.json keeps its original contract unchanged.
    stored_schema = json.loads(
        pkg.joinpath("_schemas", "llm", "proposal.json").read_text(encoding="utf-8")
    )
    assert stored_schema["required"] == [
        "id",
        "created_at",
        "source",
        "produced_by",
        "operations",
        "status",
    ]
    assert stored_schema["$defs"]["source_span"]["required"] == [
        "path",
        "start_line",
        "end_line",
    ]


def test_operations_only_accepted_on_first_try_and_retry(tmp_path, monkeypatch):
    vault, raw = _vault(tmp_path)
    _allow_default_endpoint(monkeypatch)
    # First try: operations only, omitting source_span.path on create_page.
    calls = _install_transport(monkeypatch, [_wrap_chat(_ops_only_create(span_path=None))])
    first = propose.propose_from_raw(raw, vault)
    saved = json.loads((vault / first.path).read_text(encoding="utf-8"))
    assert saved["operations"][0]["source_span"]["path"] == "raw/demo.md"
    assert "propose-response" in calls[0]["messages"][0]["content"]
    assert saved["created_at"].endswith("Z")
    assert proposals.validate_proposal_dict(saved, check_formats=True) == []

    # Retry path: first reply non-JSON, second reply operations-only.
    raw2 = vault / "raw" / "demo2.md"
    raw2.write_text("Second synthetic document.\n", encoding="utf-8")
    calls2 = _install_transport(
        monkeypatch,
        [b"not valid json", _wrap_chat(_ops_only_create(path="wiki/concepts/Demo2.md", span_path=None))],
    )
    second = propose.propose_from_raw(raw2, vault)
    assert len(calls2) == 2
    retry_msg = calls2[1]["messages"][1]["content"]
    assert "propose-response" in retry_msg
    assert '"required": ["operations"]' in retry_msg or '"operations"' in retry_msg
    saved2 = json.loads((vault / second.path).read_text(encoding="utf-8"))
    assert saved2["operations"][0]["source_span"]["path"] == "raw/demo2.md"


def test_credential_in_ignored_bookkeeping_field_is_still_caught(tmp_path, monkeypatch):
    vault, raw = _vault(tmp_path)
    cfg = vault / ".octopus-kb" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        'version = 1\n[llm]\ndefault_profile = "test"\n'
        '[llm.profiles.test]\nbase_url = "http://localhost:11434/v1"\n'
        f'model = "{SERVED}"\napi_key_env = "TEST_T1_SECRET"\n',
        encoding="utf-8",
    )

    leaked = _ops_only_append()
    leaked["id"] = f"leaked-{OPAQUE_SECRET}"
    leaked["created_at"] = "not-a-date"
    _install_transport(monkeypatch, [_wrap_chat(leaked)])
    monkeypatch.setenv("TEST_T1_SECRET", OPAQUE_SECRET)
    _allow_default_endpoint(monkeypatch)

    with pytest.raises(propose.ProposeRuntimeError, match="model_output_contains_credential"):
        propose.propose_from_raw(raw, vault)

    for subdir in ("proposals", "interpretations"):
        d = vault / ".octopus-kb" / subdir
        assert not d.exists() or list(d.rglob("*.json")) == []
    assert list((vault / ".octopus-kb" / "rejections").glob("*-model_output_contains_credential.json"))


def test_unknown_top_level_field_refused_and_known_bookkeeping_ignored(tmp_path, monkeypatch):
    vault, raw = _vault(tmp_path)
    _allow_default_endpoint(monkeypatch)

    with_unknown = _ops_only_append()
    with_unknown["unexpected_extra"] = "nope"
    _install_transport(monkeypatch, [_wrap_chat(with_unknown)])
    with pytest.raises(propose.ProposeRuntimeError, match="proposal schema invalid"):
        propose.propose_from_raw(raw, vault)
    assert not (vault / ".octopus-kb" / "proposals").exists() or not list(
        (vault / ".octopus-kb" / "proposals").glob("*.json")
    )
    assert not (vault / ".octopus-kb" / "interpretations").exists() or not list(
        (vault / ".octopus-kb" / "interpretations").rglob("*.json")
    )

    # Known bookkeeping fields (even with bogus values) are ignored.
    with_bookkeeping = _ops_only_append()
    with_bookkeeping["id"] = "ignored-id"
    with_bookkeeping["created_at"] = "not-a-date"
    with_bookkeeping["source"] = {"kind": "raw_file", "path": "raw/WRONG.md", "sha256": "0" * 64}
    with_bookkeeping["produced_by"] = {"provider_profile": "x", "model": "x", "prompt_version": "x"}
    with_bookkeeping["status"] = "applied"
    _install_transport(monkeypatch, [_wrap_chat(with_bookkeeping)])
    res = propose.propose_from_raw(raw, vault)
    saved = json.loads((vault / res.path).read_text(encoding="utf-8"))
    assert saved["status"] == "pending"
    assert saved["source"]["path"] == "raw/demo.md"
    assert proposals.validate_proposal_dict(saved, check_formats=True) == []


def test_model_supplied_span_path_cannot_alter_lineage_and_bound_part_keeps_path(monkeypatch, world):  # noqa: F811
    v, reviewer, _ = world
    _seed_wiki(v)
    built, _res, page = _activate_partial(v, reviewer)
    _allow_default_endpoint(monkeypatch)

    # 1. Ordinary raw file where model tries to inject a managed revision path into source_span.
    raw = v / "raw" / "ordinary.md"
    raw.parent.mkdir(exist_ok=True)
    raw.write_text("Ordinary note.\n", encoding="utf-8")
    _install_transport(
        monkeypatch,
        [
            _wrap_chat(
                {
                    "operations": [
                        {
                            "op": "add_alias",
                            "target_page": "wiki/LOG.md",
                            "alias": "LogAlias",
                            "rationale": "alias",
                            "confidence": 1.0,
                            "source_span": {"path": page, "start_line": 1, "end_line": 1},
                        }
                    ]
                }
            )
        ],
    )
    ordinary_res = propose.propose_from_raw(raw, v)
    ordinary_saved = json.loads((v / ordinary_res.path).read_text(encoding="utf-8"))
    assert ordinary_saved["operations"][0]["source_span"]["path"] == "raw/ordinary.md"
    assert not (v / ".octopus-kb" / "lineage" / f"{ordinary_res.proposal_id}.json").exists()

    # 2. Bound part vs revision page each keep their own path and SHA-256.
    part = built["parts"][0]
    _install_transport(
        monkeypatch,
        [
            _wrap_chat(_ops_only_create(path="wiki/concepts/FromPart.md", span_path=page)),
            _wrap_chat(_ops_only_create(path="wiki/concepts/FromRev.md", span_path="raw/wrong.md")),
        ],
    )
    part_res = propose.propose_from_part(part, v)
    rev_res = propose.propose_from_raw(v / page, v)

    expected_part_path = f".octopus-kb/part-propose/{part['part_digest']}.md"
    for res, expected_path in ((part_res, expected_part_path), (rev_res, page)):
        saved = json.loads((v / res.path).read_text(encoding="utf-8"))
        assert saved["source"]["path"] == expected_path
        assert saved["operations"][0]["source_span"]["path"] == expected_path
        assert saved["source"]["sha256"] == hashlib.sha256((v / expected_path).read_bytes()).hexdigest()
        assert lineage.assess_lineage(v, saved, approval=built["approval"], now=NOW).allowed


def test_multiline_masked_key_defers_with_redaction_changes_lines_and_zero_calls(tmp_path, monkeypatch):
    vault, raw = _vault(tmp_path)
    _allow_default_endpoint(monkeypatch)
    raw.write_text(
        "Heading\n"
        "-----BEGIN PRIVATE KEY-----\n"
        "synthetic-key-line\n"
        "-----END PRIVATE KEY-----\n"
        "Conclusion.\n",
        encoding="utf-8",
    )
    calls = _install_transport(monkeypatch, [_wrap_chat(_ops_only_append())])
    with pytest.raises(propose.ProposeDeferred) as caught:
        propose.propose_from_raw(raw, vault)
    assert caught.value.reason == "redaction_changes_lines"
    assert calls == []
    deferred = json.loads((vault / caught.value.path).read_text(encoding="utf-8"))
    assert deferred["reason"] == "redaction_changes_lines"


def test_invalid_date_refused_on_creation_and_accepted_on_old_stored_file(tmp_path, monkeypatch):
    vault, raw = _vault(tmp_path)
    _allow_default_endpoint(monkeypatch)

    old = json.loads(LEGACY_FIXTURE.read_text(encoding="utf-8"))
    old["created_at"] = "not-a-date"
    old["source"]["sha256"] = hashlib.sha256(raw.read_bytes()).hexdigest()
    # Stored validation accepts old invalid date.
    assert proposals.validate_proposal_dict(old) == []
    # Creation-mode format validation refuses invalid date.
    assert proposals.validate_proposal_dict(old, check_formats=True)
    assert proposals.validate_proposal_error_paths(old, check_formats=True) == ["/created_at"]

    # Direct save_proposal for a new file refuses invalid date.
    with pytest.raises(proposals.ValidateInputError):
        proposals.save_proposal(old, vault)

    # Stored file already on disk still passes dry validate_proposal_file.
    p_dir = vault / ".octopus-kb" / "proposals"
    p_dir.mkdir(parents=True, exist_ok=True)
    stored_path = p_dir / f"{old['id']}.json"
    stored_path.write_text(json.dumps(old, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    val_res = validate_proposal_file(stored_path, vault, apply=False)
    assert "schema.proposal_invalid" not in {r["rule_id"] for r in val_res.rule_results}

    # propose_from_raw refuses invalid creation timestamp when generating a new file.
    _install_transport(monkeypatch, [_wrap_chat(_ops_only_append())])
    monkeypatch.setattr(propose, "_now_utc_iso", lambda: "not-a-date")
    with pytest.raises(propose.ProposeRuntimeError, match="proposal schema invalid"):
        propose.propose_from_raw(raw, vault)


def test_changing_enum_in_page_meta_schema_changes_prompt(tmp_path, monkeypatch):
    vault, raw = _vault(tmp_path)
    _allow_default_endpoint(monkeypatch)
    calls = _install_transport(monkeypatch, [_wrap_chat(_ops_only_append()), _wrap_chat(_ops_only_append())])

    propose.propose_from_raw(raw, vault)
    first_prompt = calls[0]["messages"][0]["content"]
    assert "title" in first_prompt and "summary" in first_prompt
    assert "wiki/" in first_prompt

    custom_schema = json.loads(
        (PKG_ROOT / "_schemas" / "page-meta.json").read_text(encoding="utf-8")
    )
    custom_schema["properties"]["type"]["enum"].append("synthetic_custom_type")
    schema_file = tmp_path / "custom-page-meta.json"
    schema_file.write_text(json.dumps(custom_schema), encoding="utf-8")
    monkeypatch.setattr(propose, "_page_meta_schema_path", lambda: schema_file)

    raw2 = vault / "raw" / "demo2.md"
    raw2.write_text("Second note.\n", encoding="utf-8")
    propose.propose_from_raw(raw2, vault)
    second_prompt = calls[1]["messages"][0]["content"]
    assert "synthetic_custom_type" in second_prompt
    assert "synthetic_custom_type" not in first_prompt


# --- Replay, race, crash, repair, historical compatibility, collisions, CLI ---


def test_operation_span_rules_in_response_schema(tmp_path, monkeypatch):
    vault, raw = _vault(tmp_path)
    _allow_default_endpoint(monkeypatch)

    # append_log with source_span is refused.
    bad_append = _ops_only_append()
    bad_append["operations"][0]["source_span"] = {"start_line": 1, "end_line": 1}
    _install_transport(monkeypatch, [_wrap_chat(bad_append)])
    with pytest.raises(propose.ProposeRuntimeError, match="proposal schema invalid"):
        propose.propose_from_raw(raw, vault)

    # create_page without source_span is refused.
    bad_create = _ops_only_create()
    del bad_create["operations"][0]["source_span"]
    _install_transport(monkeypatch, [_wrap_chat(bad_create)])
    with pytest.raises(propose.ProposeRuntimeError, match="proposal schema invalid"):
        propose.propose_from_raw(raw, vault)

    # add_alias without source_span is accepted; add_alias with path-less source_span stamps path.
    raw2 = vault / "raw" / "alias1.md"
    raw2.write_text("Alias source one.\n", encoding="utf-8")
    _install_transport(
        monkeypatch,
        [
            _wrap_chat(
                {
                    "operations": [
                        {
                            "op": "add_alias",
                            "target_page": "wiki/LOG.md",
                            "alias": "A1",
                            "rationale": "alias",
                            "confidence": 0.9,
                        }
                    ]
                }
            )
        ],
    )
    res1 = propose.propose_from_raw(raw2, vault)
    saved1 = json.loads((vault / res1.path).read_text(encoding="utf-8"))
    assert "source_span" not in saved1["operations"][0]

    raw3 = vault / "raw" / "alias2.md"
    raw3.write_text("Alias source two.\n", encoding="utf-8")
    _install_transport(
        monkeypatch,
        [
            _wrap_chat(
                {
                    "operations": [
                        {
                            "op": "add_alias",
                            "target_page": "wiki/LOG.md",
                            "alias": "A2",
                            "rationale": "alias",
                            "confidence": 0.9,
                            "source_span": {"start_line": 1, "end_line": 1},
                        }
                    ]
                }
            )
        ],
    )
    res2 = propose.propose_from_raw(raw3, vault)
    saved2 = json.loads((vault / res2.path).read_text(encoding="utf-8"))
    assert saved2["operations"][0]["source_span"]["path"] == "raw/alias2.md"


def test_retry_prompt_also_checks_redaction_line_preservation(tmp_path, monkeypatch):
    vault, raw = _vault(tmp_path)
    _allow_default_endpoint(monkeypatch)
    calls = _install_transport(monkeypatch, [b"not-json", _wrap_chat(_ops_only_append())])
    seen_message_counts: list[int] = []
    orig_check = propose._check_redaction_line_preservation

    def spy_check(policy, **kwargs):
        seen_message_counts.append(len(kwargs["redacted_messages"]))
        return orig_check(policy, **kwargs)

    monkeypatch.setattr(propose, "_check_redaction_line_preservation", spy_check)
    propose.propose_from_raw(raw, vault)
    assert len(calls) == 2
    assert seen_message_counts == [1, 2]


def test_replay_byte_identical_and_second_profile_same_endpoint_model_reuses_saved(tmp_path, monkeypatch):
    vault, raw = _vault(tmp_path)
    cfg = vault / ".octopus-kb" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        'version = 1\n[llm]\ndefault_profile = "prof_a"\n'
        '[llm.profiles.prof_a]\nbase_url = "http://localhost:11434/v1"\n'
        f'model = "{SERVED}"\n'
        '[llm.profiles.prof_b]\nbase_url = "http://localhost:11434/v1"\n'
        f'model = "{SERVED}"\n',
        encoding="utf-8",
    )
    calls = _install_transport(monkeypatch, [_wrap_chat(_ops_only_append())])
    _allow_default_endpoint(monkeypatch)

    timestamps = iter(
        [
            "2026-12-19T01:00:00Z",
            "2026-12-19T01:00:01Z",
            "2026-12-19T02:00:00Z",
            "2026-12-19T03:00:00Z",
        ]
    )
    monkeypatch.setattr(propose, "_now_utc_iso", lambda: next(timestamps))

    first = propose.propose_from_raw(raw, vault, profile_name="prof_a")
    saved_path = vault / first.path
    original_bytes = saved_path.read_bytes()

    # Same profile replay at a later time: byte-identical.
    second = propose.propose_from_raw(raw, vault, profile_name="prof_a")
    assert second.replayed is True
    assert saved_path.read_bytes() == original_bytes
    assert len(calls) == 1

    # Second profile with same endpoint & model: reuses saved proposal byte-identically (fixes P6).
    third = propose.propose_from_raw(raw, vault, profile_name="prof_b")
    assert third.replayed is True
    assert third.proposal_id == first.proposal_id
    assert saved_path.read_bytes() == original_bytes
    assert json.loads(saved_path.read_text(encoding="utf-8"))["produced_by"]["provider_profile"] == "prof_a"
    assert len(calls) == 1


@pytest.mark.parametrize("same_reply", [True, False])
def test_two_processes_race_converge_on_winner_and_one_saved_proposal(tmp_path, same_reply):
    vault, raw = _vault(tmp_path)
    ctx = mp.get_context("spawn")
    barrier = ctx.Barrier(2)
    queue = ctx.Queue()
    entries = ("2026-12-19: same", "2026-12-19: same") if same_reply else ("2026-12-19: first", "2026-12-19: second")
    procs = [
        ctx.Process(target=_race_worker, args=(str(vault), str(raw), entry, barrier, queue))
        for entry in entries
    ]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(20)
        assert proc.exitcode == 0

    id1, bytes1 = queue.get(timeout=5)
    id2, bytes2 = queue.get(timeout=5)
    assert id1 == id2
    assert bytes1 == bytes2
    assert len(list((vault / ".octopus-kb" / "proposals").glob("*.json"))) == 1
    winners = [
        json.loads(p.read_text(encoding="utf-8"))
        for p in (vault / ".octopus-kb" / "interpretations" / "records").glob("*.json")
        if json.loads(p.read_text(encoding="utf-8")).get("accepted") is True
    ]
    assert len(winners) == 1


def test_missing_record_repair_equal_and_refuse_different(tmp_path, monkeypatch):
    vault, raw = _vault(tmp_path)
    _allow_default_endpoint(monkeypatch)
    calls = _install_transport(
        monkeypatch,
        [
            _wrap_chat(_ops_only_append("2026-12-19: original")),
            _wrap_chat(_ops_only_append("2026-12-19: different")),
            _wrap_chat(_ops_only_append("2026-12-19: original")),
        ],
    )
    first = propose.propose_from_raw(raw, vault)
    saved_path = vault / first.path
    saved_bytes = saved_path.read_bytes()

    store = controls.InterpretationStore(vault)
    old_winner = store.read_winner(first.proposal_id)
    assert old_winner is not None
    idx_path = store._index(first.proposal_id)
    idx_before = idx_path.read_bytes()
    (store.root / "records" / f"{old_winner['record_id']}.json").unlink()
    assert isinstance(store.lookup(first.proposal_id), controls.ReplayUnavailable)

    # Different operations: refused, index unchanged.
    with pytest.raises(proposals.ProposalCollisionError):
        propose.propose_from_raw(raw, vault)
    assert idx_path.read_bytes() == idx_before
    assert isinstance(store.lookup(first.proposal_id), controls.ReplayUnavailable)
    assert saved_path.read_bytes() == saved_bytes
    assert len(calls) == 2

    # Equal operations: repairs record, keeps saved proposal byte-identical.
    repaired = propose.propose_from_raw(raw, vault)
    assert repaired.proposal_id == first.proposal_id
    assert saved_path.read_bytes() == saved_bytes
    assert len(calls) == 3
    new_winner = store.read_winner(first.proposal_id)
    assert new_winner is not None
    assert new_winner["regenerated_from"] == old_winner["record_id"]

    # Next call hits repaired cache and sends nothing.
    cached = propose.propose_from_raw(raw, vault)
    assert cached.replayed is True
    assert cached.proposal_id == first.proposal_id
    assert saved_path.read_bytes() == saved_bytes
    assert len(calls) == 3


def test_crash_after_publish_recovers_with_one_send_total(tmp_path, monkeypatch):
    vault, raw = _vault(tmp_path)
    monkeypatch.delenv("OCTOPUS_KB_MODEL_POLICY", raising=False)
    monkeypatch.delenv("OCTOPUS_KB_VAULTS", raising=False)
    monkeypatch.delenv("OCTOPUS_KB_CONFIG", raising=False)
    ctx = mp.get_context("spawn")
    proc = ctx.Process(target=_crash_worker, args=(str(vault), str(raw), "after_publish", 71))
    proc.start()
    proc.join(20)
    assert proc.exitcode == 71

    assert not (vault / ".octopus-kb" / "proposals").exists() or not list(
        (vault / ".octopus-kb" / "proposals").glob("*.json")
    )
    assert list((vault / ".octopus-kb" / "interpretations" / "index").glob("*.json"))

    calls = _install_transport(monkeypatch, [_wrap_chat(_ops_only_append("must-not-be-called"))])
    recovered = propose.propose_from_raw(raw, vault)
    assert recovered.replayed is True
    assert calls == []
    saved = json.loads((vault / recovered.path).read_text(encoding="utf-8"))
    assert saved["operations"][0]["entry"] == "2026-12-19: crash-test"


def test_crash_after_save_recovers_lineage_and_original_approval_applies(world, monkeypatch):  # noqa: F811
    v, reviewer, _ = world
    _seed_wiki(v)
    built, _res, page = _activate_partial(v, reviewer)
    _allow_default_endpoint(monkeypatch)
    monkeypatch.delenv("OCTOPUS_KB_CONFIG", raising=False)

    ctx = mp.get_context("spawn")
    proc = ctx.Process(target=_crash_worker, args=(str(v), str(v / page), "after_save", 72))
    proc.start()
    proc.join(20)
    assert proc.exitcode == 72

    saved_path = next((v / ".octopus-kb" / "proposals").glob("*.json"))
    saved_bytes = saved_path.read_bytes()
    saved_obj = json.loads(saved_bytes.decode("utf-8"))
    assert not (v / ".octopus-kb" / "lineage" / f"{saved_obj['id']}.json").exists()
    assert lineage.assess_lineage(v, saved_obj, approval=built["approval"], now=NOW).reason == "lineage_missing"

    vaults_env = os.environ.get("OCTOPUS_KB_VAULTS")
    calls = _install_transport(monkeypatch, [_wrap_chat(_ops_only_append("must-not-be-called"))])
    _allow_default_endpoint(monkeypatch)
    if vaults_env is not None:
        monkeypatch.setenv("OCTOPUS_KB_VAULTS", vaults_env)
    recovered = propose.propose_from_raw(v / page, v)
    assert recovered.replayed is True
    assert calls == []
    assert saved_path.read_bytes() == saved_bytes
    assert (v / ".octopus-kb" / "lineage" / f"{saved_obj['id']}.json").is_file()
    assert lineage.assess_lineage(v, saved_obj, approval=built["approval"], now=NOW).allowed
    assert apply_proposal(v, saved_obj, approval=built["approval"], now=NOW).status == "applied"


def test_apply_cannot_run_between_save_and_lineage(world, monkeypatch):  # noqa: F811
    v, reviewer, _ = world
    _seed_wiki(v)
    built, _res, page = _activate_partial(v, reviewer)
    _allow_default_endpoint(monkeypatch)
    _install_transport(monkeypatch, [_wrap_chat(_ops_only_append("2026-12-19: locked"))])

    saved_ready = threading.Event()
    release_lineage = threading.Event()
    saved_holder: list[Path] = []
    orig_save = propose.save_proposal

    def slow_save(proposal, vault_root):
        path = orig_save(proposal, vault_root)
        saved_holder.append(path)
        saved_ready.set()
        assert release_lineage.wait(10)
        return path

    monkeypatch.setattr(propose, "save_proposal", slow_save)

    propose_errors: list[BaseException] = []

    def run_propose():
        try:
            propose.propose_from_raw(v / page, v)
        except BaseException as exc:  # pragma: no cover - diagnostic capture
            propose_errors.append(exc)

    t_prop = threading.Thread(target=run_propose)
    t_prop.start()
    assert saved_ready.wait(10)

    apply_done = threading.Event()
    apply_statuses: list[str] = []
    proposal_data = json.loads(saved_holder[0].read_text(encoding="utf-8"))

    def run_apply():
        res = apply_proposal(v, proposal_data, approval=built["approval"], now=NOW)
        apply_statuses.append(res.status)
        apply_done.set()

    t_apply = threading.Thread(target=run_apply)
    t_apply.start()
    # apply MUST wait for propose's _vault_apply_lock instead of failing with lineage_missing.
    assert not apply_done.wait(0.25)
    release_lineage.set()
    t_prop.join(10)
    t_apply.join(10)
    assert propose_errors == []
    assert apply_statuses == ["applied"]


def test_required_lineage_failure_raises_while_unbound_part_still_succeeds(world, monkeypatch):  # noqa: F811
    v, reviewer, _ = world
    _seed_wiki(v)
    built, _res, page = _activate_partial(v, reviewer)
    _allow_default_endpoint(monkeypatch)
    _install_transport(monkeypatch, [_wrap_chat(_ops_only_append("2026-12-19: lineage-fail"))])

    # Simulate unresolved managed source (write_lineage returns None for a required revision source).
    monkeypatch.setattr(propose, "write_lineage", lambda root, proposal: None)
    with pytest.raises(propose.ProposeRuntimeError, match="lineage"):
        propose.propose_from_raw(v / page, v)

    # Unbound part (no staged part for this digest) still succeeds when write_lineage returns None.
    monkeypatch.setattr(propose, "write_lineage", lineage.write_lineage)
    _install_transport(monkeypatch, [_wrap_chat(_ops_only_append("2026-12-19: unbound"))])
    unbound = propose.propose_from_part({"body": "UNBOUND-BODY", "part_digest": "cd" * 32}, v)
    assert unbound.proposal_id


def test_historical_v061_proposal_replays_unchanged_with_own_key_and_prompt_version(tmp_path, monkeypatch):
    vault, raw = _vault(tmp_path)
    _allow_default_endpoint(monkeypatch)

    prior = json.loads(LEGACY_FIXTURE.read_text(encoding="utf-8"))
    # _vault() already writes raw/demo.md matching the historical fixture's SHA-256.
    assert hashlib.sha256(raw.read_bytes()).hexdigest() == prior["source"]["sha256"]

    old_prompt_sha = prior["produced_by"]["prompt_version"].split("@sha256:", 1)[1]
    p_dir = vault / ".octopus-kb" / "proposals"
    p_dir.mkdir(parents=True, exist_ok=True)
    saved_path = p_dir / f"{prior['id']}.json"
    prior_bytes = LEGACY_FIXTURE.read_bytes()
    saved_path.write_bytes(prior_bytes)

    # Seed historical InterpretationStore winner (full v0.6.1 JSON reply) under the historical key.
    store = controls.InterpretationStore(vault)
    store.publish(prior["id"], json.dumps(prior), served_model=SERVED)

    # Replay with historical key and prompt version -> returned unchanged, 0 network calls.
    monkeypatch.setattr(propose, "interpretation_key", lambda **kwargs: prior["id"])
    orig_prompt_path = propose._prompt_path
    old_prompt_file = tmp_path / "v061-propose.md"
    # Match the exact v0.6.1 prompt bytes if needed via a small monkeypatch on hashlib? Better: test prompt_version equality too!
    calls = _install_transport(monkeypatch, [_wrap_chat(_ops_only_append("must-not-call"))])

    # With NEW prompt version (not matching prior's prompt_version): MUST collide!
    with pytest.raises(proposals.ProposalCollisionError):
        propose.propose_from_raw(raw, vault)
    assert saved_path.read_bytes() == prior_bytes

    # With historical prompt version matching prior: replays byte-identically with 0 sends!
    old_prompt_file.write_text("legacy template\n", encoding="utf-8")
    monkeypatch.setattr(propose, "_prompt_path", lambda: old_prompt_file)
    orig_sha = hashlib.sha256

    class _FakeHash:
        def __init__(self, data: bytes):
            self._data = data

        def hexdigest(self) -> str:
            if self._data == b"legacy template\n":
                return old_prompt_sha
            return orig_sha(self._data).hexdigest()

    monkeypatch.setattr(propose.hashlib, "sha256", lambda data=b"": _FakeHash(data))
    res = propose.propose_from_raw(raw, vault)
    monkeypatch.setattr(propose, "_prompt_path", orig_prompt_path)
    assert res.replayed is True
    assert res.proposal_id == prior["id"]
    assert saved_path.read_bytes() == prior_bytes
    assert calls == []


def test_historical_unstamped_span_allowed_only_from_store_and_current_edited_span_collides(tmp_path, monkeypatch):
    vault, raw = _vault(tmp_path)
    _allow_default_endpoint(monkeypatch)

    # 1. Current proposal: model supplies raw/WRONG.md, system stamps raw/demo.md and publishes normalized reply.
    _install_transport(
        monkeypatch,
        [_wrap_chat(_ops_only_create(span_path="raw/WRONG.md"))],
    )
    res = propose.propose_from_raw(raw, vault)
    saved_path = vault / res.path
    saved = json.loads(saved_path.read_text(encoding="utf-8"))
    assert saved["operations"][0]["source_span"]["path"] == "raw/demo.md"

    # Editing span path in current proposal back to model's original path MUST collide!
    tampered = copy.deepcopy(saved)
    tampered["operations"][0]["source_span"]["path"] = "raw/WRONG.md"
    saved_path.write_text(json.dumps(tampered, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    with pytest.raises(proposals.ProposalCollisionError):
        propose.propose_from_raw(raw, vault)

    # 2. Historical store record containing an unstamped span path allows byte-identical reuse
    #    ONLY while that store record exists.
    store = controls.InterpretationStore(vault)
    key = res.proposal_id
    # Replace winner record with a historical un-normalized response containing raw/WRONG.md.
    idx = store._index(key)
    rec_id = json.loads(idx.read_text(encoding="utf-8"))["record_id"]
    rec_path = store.root / "records" / f"{rec_id}.json"
    rec = json.loads(rec_path.read_text(encoding="utf-8"))
    rec["response_text"] = json.dumps(tampered)
    rec_path.write_text(json.dumps(rec, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    before = saved_path.read_bytes()

    replayed = propose.propose_from_raw(raw, vault)
    assert replayed.replayed is True
    assert saved_path.read_bytes() == before

    # If that historical store evidence is deleted, a fresh reply CANNOT match the unstamped span!
    rec_path.unlink()
    _install_transport(
        monkeypatch,
        [_wrap_chat(_ops_only_create(span_path="raw/WRONG.md"))],
    )
    with pytest.raises(proposals.ProposalCollisionError):
        propose.propose_from_raw(raw, vault)


@pytest.mark.parametrize(
    "mutation",
    ["status", "source", "model", "operation", "bool_in_confidence", "bool_in_frontmatter"],
)
def test_saved_proposal_edits_are_collisions(tmp_path, monkeypatch, mutation):
    vault, raw = _vault(tmp_path)
    _allow_default_endpoint(monkeypatch)
    _install_transport(
        monkeypatch,
        [_wrap_chat(_ops_only_create(frontmatter_extra={"version_num": 1}))],
    )
    res = propose.propose_from_raw(raw, vault)
    saved_path = vault / res.path
    edited = json.loads(saved_path.read_text(encoding="utf-8"))

    if mutation == "status":
        edited["status"] = "applied"
    elif mutation == "source":
        edited["source"]["path"] = "raw/other.md"
    elif mutation == "model":
        edited["produced_by"]["model"] = "other-model"
    elif mutation == "operation":
        edited["operations"][0]["body"] = "# Changed\n"
    elif mutation == "bool_in_confidence":
        edited["operations"][0]["confidence"] = True
    elif mutation == "bool_in_frontmatter":
        edited["operations"][0]["frontmatter"]["version_num"] = True

    saved_path.write_text(json.dumps(edited, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    with pytest.raises(proposals.ProposalCollisionError):
        propose.propose_from_raw(raw, vault)


def test_cli_reports_collision_and_lock_error_as_one_line_no_traceback(tmp_path, monkeypatch, capsys):
    vault, raw = _vault(tmp_path)
    _allow_default_endpoint(monkeypatch)
    _install_transport(monkeypatch, [_wrap_chat(_ops_only_append())])
    res = propose.propose_from_raw(raw, vault)

    # Collision via CLI
    saved_path = vault / res.path
    edited = json.loads(saved_path.read_text(encoding="utf-8"))
    edited["operations"][0]["entry"] = "2026-12-19: tampered"
    saved_path.write_text(json.dumps(edited, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    rc = cli.main(["propose", str(raw), "--vault", str(vault), "--json"])
    assert rc != 0
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert len(captured.err.strip().splitlines()) == 1
    assert "proposal id already exists" in captured.err

    # Lock error via CLI (same-thread re-entry while apply lock is held -> ValidateRuntimeError)
    with txn._vault_apply_lock(vault):
        with pytest.raises(proposals.ValidateRuntimeError, match="vault_lock_already_held"):
            propose.propose_from_raw(raw, vault)
        rc_lock = cli.main(["propose", str(raw), "--vault", str(vault), "--json"])
    assert rc_lock != 0
    captured_lock = capsys.readouterr()
    assert "Traceback" not in captured_lock.err
    assert len(captured_lock.err.strip().splitlines()) == 1
    assert "vault_lock_already_held" in captured_lock.err
