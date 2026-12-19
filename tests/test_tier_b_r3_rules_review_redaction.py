"""Tier B round 3 regression tests for C7 (no tracebacks), C8 (plain review output), and C9 (redaction spans/variants)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from time import perf_counter

import pytest

from octopus_kb_compound import apply as apply_mod
from octopus_kb_compound import cli, controls, inbox, propose as pr
from octopus_kb_compound.validators.declarative import RuleSchemaError, load_rules
from tests.test_apply import _append_log_proposal, _seed, _write_proposal
from tests.test_phase1c_controls import _ACCOUNTING, _install_transport, _proposal, _vault


REMOTE = "https://remote.example.invalid/v1"
LOOPBACK = "http://127.0.0.1:11434/v1"
MODEL = "qwen2.5:7b-instruct"
POLICY_ENV = "OCTOPUS_KB_MODEL_POLICY"
PREF = "sk-proj-" + "Kz7" * 13
VAL = "alphaTest9SecretOnly"
OPAQUE = "opaqueSyntheticCredential" + "7" * 25 + "SyntheticTrailingSegment"


def _setup_outbound(tmp_path: Path, monkeypatch, endpoint: str = REMOTE) -> tuple[Path, Path]:
    vault, raw = _vault(tmp_path)
    cfg = tmp_path / "external.toml"
    cfg.write_text(
        'version = 1\n[llm]\ndefault_profile = "test"\n'
        '[llm.profiles.test]\napi_key_env = "TEST_R3_C9_KEY"\n'
        f"base_url = {json.dumps(endpoint)}\n"
        f'model = "{MODEL}"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("OCTOPUS_KB_CONFIG", str(cfg))
    monkeypatch.setenv("TEST_R3_C9_KEY", OPAQUE)
    monkeypatch.setenv(
        POLICY_ENV,
        json.dumps({"endpoints": [{"name": "test", "base_url": endpoint, "model": MODEL, "accounting": _ACCOUNTING}]}),
    )
    return vault, raw


def _snapshot(vault: Path) -> dict[str, tuple[int, bytes | None]]:
    out: dict[str, tuple[int, bytes | None]] = {}
    for p in sorted(vault.rglob("*")):
        rel = p.relative_to(vault).as_posix()
        st = p.lstat()
        out[rel] = (st.st_mode, p.read_bytes() if p.is_file() and not p.is_symlink() else None)
    return out


# --- C7: Cyclic YAML rules, approval file errors, and inbox stat EIO ---


@pytest.mark.parametrize(
    "yaml_body",
    [
        "version: 1\nrules: &cycle [*cycle]\n",
        "version: 1\nrules: &a [{b: *a}]\n",
        "version: 1\nrules: &m {self: *m}\n",
    ],
)
def test_c7_cyclic_yaml_rules_rejected_with_exit_2_across_entry_points(tmp_path, capsys, yaml_body):
    vault = _seed(tmp_path)
    prop = _append_log_proposal("p-cycle")
    prop_file = _write_proposal(vault, prop)
    inbox_file = vault / ".octopus-kb" / "inbox" / "p-cycle.json"
    inbox_file.parent.mkdir(parents=True, exist_ok=True)
    inbox_file.write_text(json.dumps(prop), encoding="utf-8")

    rules_file = vault / ".octopus-kb" / "rules.yaml"
    rules_file.parent.mkdir(parents=True, exist_ok=True)
    rules_file.write_text(yaml_body, encoding="utf-8")

    with pytest.raises(RuleSchemaError, match="cyclic|recursive"):
        load_rules(apply_mod._builtins_rules_path(), rules_file)

    for argv in (
        ["validate", str(prop_file), "--vault", str(vault)],
        ["inbox", "--vault", str(vault), "--review", "p-cycle"],
        ["inbox", "--vault", str(vault), "--review", "p-cycle", "--accept"],
    ):
        assert cli.main(argv) == 2
        assert capsys.readouterr().err.strip()
    assert (vault / "wiki" / "LOG.md").read_bytes() == b"# Log\n"


def test_c7_non_cyclic_yaml_anchor_dag_still_loads(tmp_path):
    rules_file = tmp_path / "rules.yaml"
    rules_file.write_text(
        "version: 1\n"
        "rules:\n"
        "  - id: local.a\n"
        "    applies_to: &ops [append_log]\n"
        "    check: {op_count: {gt: 99}}\n"
        "    verdict: defer\n"
        "    reason_template: too many\n"
        "  - id: local.b\n"
        "    applies_to: *ops\n"
        "    check: {op_count: {gt: 100}}\n"
        "    verdict: defer\n"
        "    reason_template: too many\n",
        encoding="utf-8",
    )
    loaded = load_rules(apply_mod._builtins_rules_path(), rules_file)
    ids = {r.id for r in loaded}
    assert {"local.a", "local.b"}.issubset(ids)


@pytest.mark.parametrize("entry", ["validate", "review", "accept"])
@pytest.mark.parametrize("kind", ["missing", "invalid_json", "non_object", "eio"])
def test_c7_approval_file_errors_exit_cleanly_at_all_three_entry_points(tmp_path, monkeypatch, capsys, entry, kind):
    vault = _seed(tmp_path)
    prop = _append_log_proposal("p-ap")
    prop_file = _write_proposal(vault, prop)
    inbox_file = vault / ".octopus-kb" / "inbox" / "p-ap.json"
    inbox_file.parent.mkdir(parents=True, exist_ok=True)
    inbox_file.write_text(json.dumps(prop), encoding="utf-8")

    ap = tmp_path / "approval.json"
    if kind == "invalid_json":
        ap.write_text("not-json", encoding="utf-8")
    elif kind == "non_object":
        ap.write_text("[]", encoding="utf-8")
    elif kind == "eio":
        ap.write_text("{}", encoding="utf-8")
        orig_read_text = Path.read_text

        def broken_read(self, *args, **kwargs):
            if self == ap:
                raise OSError(5, "approval read failed")
            return orig_read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", broken_read)

    if entry == "validate":
        argv = ["validate", str(prop_file), "--vault", str(vault), "--approval", str(ap), "--json"]
    elif entry == "review":
        argv = ["inbox", "--vault", str(vault), "--review", "p-ap", "--approval", str(ap), "--json"]
    else:
        argv = ["inbox", "--vault", str(vault), "--review", "p-ap", "--accept", "--approval", str(ap), "--json"]

    before = _snapshot(vault)
    rc = cli.main(argv)
    assert rc == (1 if kind == "eio" else 2)
    assert capsys.readouterr().err.strip()
    assert _snapshot(vault) == before


@pytest.mark.parametrize("accept", [False, True])
def test_c7_inbox_stat_eio_exits_1_with_no_traceback(tmp_path, monkeypatch, capsys, accept):
    vault = _seed(tmp_path)
    prop = _append_log_proposal("p-stat")
    inbox_file = vault / ".octopus-kb" / "inbox" / "p-stat.json"
    inbox_file.parent.mkdir(parents=True, exist_ok=True)
    inbox_file.write_text(json.dumps(prop), encoding="utf-8")

    orig_lstat = os.lstat

    def broken_lstat(path, *args, **kwargs):
        if Path(path).name == "p-stat.json":
            raise OSError(5, "inbox stat")
        return orig_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", broken_lstat)

    with pytest.raises(apply_mod.ValidateRuntimeError, match="inbox stat"):
        if accept:
            inbox.accept_inbox(vault, "p-stat")
        else:
            inbox.review_inbox(vault, "p-stat")

    argv = ["inbox", "--vault", str(vault), "--review", "p-stat", "--json"] + (["--accept"] if accept else [])
    assert cli.main(argv) == 1
    assert "inbox stat" in capsys.readouterr().err


# --- C8: Plain review prints predicted accept outcome next to rule history ---


def test_c8_plain_review_prints_predicted_accept_outcome_alongside_rule_history(tmp_path, capsys):
    vault = _seed(tmp_path)
    prop = _append_log_proposal("p-plain")
    prop["operations"][0]["confidence"] = 0.5
    inbox_file = vault / ".octopus-kb" / "inbox" / "p-plain.json"
    inbox_file.parent.mkdir(parents=True, exist_ok=True)
    inbox_file.write_text(json.dumps(prop), encoding="utf-8")

    before = _snapshot(vault)
    assert cli.main(["inbox", "--vault", str(vault), "--review", "p-plain"]) == 0
    plain = capsys.readouterr().out
    assert _snapshot(vault) == before

    lines = plain.splitlines()
    assert "verdict\tdefer" in lines
    assert "status\tdeferred" in lines
    assert "accept_preflight\tpass" in lines
    assert any(line.startswith("rule\t") and "\tdefer\t" in line for line in lines)


# --- C9: Named redaction fixes (header_fold, candidate starts, single sorted merge, dotted phone & full-width domain) ---


@pytest.mark.parametrize("endpoint", [LOOPBACK, REMOTE])
@pytest.mark.parametrize(
    "raw_text",
    [
        f"Authorization: Bearer  \r\n  {VAL}",
        f"Authorization: Bearer\t \n\t{VAL}",
        f"Authorization:  \r\n  Bearer {VAL}",
        f"Token Bearer {VAL}",
        f"Copy the token Bearer {VAL} from this example.",
    ],
)
def test_c9_header_fold_and_same_line_scheme_candidates_masked_at_transport(tmp_path, monkeypatch, endpoint, raw_text):
    vault, raw = _setup_outbound(tmp_path, monkeypatch, endpoint)
    raw.write_text(raw_text + "\n", encoding="utf-8")
    calls = _install_transport(monkeypatch, [_proposal("c9")])
    if "\n" in raw_text:
        with pytest.raises(pr.ProposeDeferred) as caught:
            pr.propose_from_raw(raw, vault)
        assert caught.value.reason == "redaction_changes_lines"
        assert calls == []
        assert VAL not in (vault / caught.value.path).read_text(encoding="utf-8")
        decision = controls.load_policy().apply(endpoint=endpoint, model=MODEL, texts=[raw_text + "\n"])
        assert decision.allowed
        assert VAL not in decision.texts[0]
        assert "[REDACTED_SECRET]" in decision.texts[0]
        return
    pr.propose_from_raw(raw, vault)
    outbound = calls[0]["messages"][0]["content"]
    assert VAL not in outbound
    assert "[REDACTED_SECRET]" in outbound


def test_c9_same_line_predicate_and_heading_preservation():
    assert controls.scan_text(f"Bearer {VAL}", "enforce") == ("[REDACTED_SECRET]", 1)
    redacted, hits = controls.scan_text(f"Token Bearer {VAL}", "enforce")
    assert VAL not in redacted and hits == 1
    assert controls.scan_text("token sk-abcdefghijklmnopqrstuvwxyz", "enforce") == ("token [REDACTED_SECRET]", 1)
    # Unindented Markdown heading after empty auth scheme line is preserved
    heading_out, _ = controls.scan_text("Authorization: Bearer\n## Notes", "enforce")
    assert "## Notes" in heading_out


def test_c9_single_sorted_merge_preserves_wider_overlapping_pii_and_scales_linearly():
    source = f"Contact user+{PREF}@example.org about this"
    redacted, hits = controls.scan_text(source, "enforce")
    assert redacted == "Contact [REDACTED_EMAIL] about this"
    assert hits == 1

    with controls.secret_scope((OPAQUE,)):
        active_email = f"Reach dev+{OPAQUE}@example.org now"
        out_active, h_active = controls.scan_text(active_email, "enforce")
        assert out_active == "Reach [REDACTED_EMAIL] now"
        assert h_active == 1

    # Observe mode masks secret inside email while leaving non-overlapping PII counted only
    obs_out, obs_hits = controls.scan_text(source, "observe")
    assert PREF not in obs_out
    assert "user+[REDACTED_SECRET]@example.org" in obs_out
    assert obs_hits == 1

    # Scaling check: doubling input should stay well below quadratic (ratio << 3.0)
    row = "Contact example@example.invalid Auth: Bearer " + "Xy5" * 12 + "\n"
    t0 = perf_counter()
    _, c1 = controls.scan_text(row * 1000, "enforce")
    dt1 = max(perf_counter() - t0, 1e-6)
    t1 = perf_counter()
    _, c2 = controls.scan_text(row * 2000, "enforce")
    dt2 = perf_counter() - t1
    assert c1 == 2000 and c2 == 4000
    assert dt2 < 0.5
    assert dt2 / dt1 < 3.0


@pytest.mark.parametrize(
    "raw_text,expected",
    [
        ("At 10:30 call 415.555.0199.", "At 10:30 call [REDACTED_PHONE]."),
        ("Call +1.415.555.0199.", "Call [REDACTED_PHONE]."),
        ("请联系li＠corp１.example.com确认", "请联系[REDACTED_EMAIL]确认"),
    ],
)
def test_c9_contact_variants_sentence_period_and_fullwidth_email_domain(tmp_path, monkeypatch, raw_text, expected):
    vault, raw = _setup_outbound(tmp_path, monkeypatch, REMOTE)
    raw.write_text(raw_text + "\n", encoding="utf-8")
    calls = _install_transport(monkeypatch, [_proposal("c9-pii")])
    pr.propose_from_raw(raw, vault)
    outbound = calls[0]["messages"][0]["content"]
    assert expected in outbound
    assert raw_text not in outbound


def test_c9_ipv4_versions_and_dates_remain_untouched():
    for safe in (
        "10.5.141.222 192.168.100.200 10.123.4567.8901",
        "于 2026-12-15 10:32:59 发布 v2.10.3。",
        "RFC 6750 and section 2.1 are covered.",
    ):
        assert controls.scan_text(safe, "enforce") == (safe, 0)
