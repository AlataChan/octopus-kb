"""Tier B round 2 regression tests for R-E (PII & text_f4), R-F (rules), and R-G (review == accept)."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from octopus_kb_compound import apply as apply_mod
from octopus_kb_compound import audit, cli, config, controls, inbox, lineage
from octopus_kb_compound.propose import ProposeInputError, propose_from_raw
from octopus_kb_compound.validators.declarative import RuleSchemaError, load_rules
from tests.test_a2_create_and_write_containment import _create_op
from tests.test_apply import _append_log_proposal, _seed, _write_proposal
from tests.test_b1_validate_apply_parity import _add_alias_op
from tests.test_phase1c_controls import _ACCOUNTING, _install_transport, _proposal, _vault
from tests.test_phase2a_lineage import NOW, _activate_partial, _propose, _seed_wiki, world  # noqa: F401


REMOTE = "https://remote.example.invalid/v1"
LOOPBACK = "http://127.0.0.1:11434/v1"
MODEL = "qwen2.5:7b-instruct"
POLICY_ENV = "OCTOPUS_KB_MODEL_POLICY"


def _setup_propose(vault: Path, monkeypatch, endpoint: str = REMOTE, *, mode_present: bool = False, mode=None) -> Path:
    meta = vault / ".octopus-kb"
    meta.mkdir(exist_ok=True)
    (meta / "config.toml").write_text(
        'version = 1\n[llm]\ndefault_profile = "test"\n'
        '[llm.profiles.test]\napi_key_env = "TEST_R2_EFG_KEY"\n'
        f"base_url = {json.dumps(endpoint)}\n"
        f'model = "{MODEL}"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("TEST_R2_EFG_KEY", "synthetic-r2-efg-key")
    ep: dict = {"base_url": endpoint, "model": MODEL, "accounting": _ACCOUNTING}
    if mode_present:
        ep["text_f4"] = mode
    monkeypatch.setenv(POLICY_ENV, json.dumps({"endpoints": [ep]}))
    return meta


def _snapshot(vault: Path) -> dict[str, tuple[int, bytes | None]]:
    out: dict[str, tuple[int, bytes | None]] = {}
    for p in sorted(vault.rglob("*")):
        rel = p.relative_to(vault).as_posix()
        st = p.lstat()
        out[rel] = (st.st_mode, p.read_bytes() if p.is_file() and not p.is_symlink() else None)
    return out


# --- R-E: text_f4 explicit null, full-width / dotted PII, TOML text_f4 rejection ---


@pytest.mark.parametrize("endpoint", [LOOPBACK, REMOTE])
@pytest.mark.parametrize("bad_mode", [None, False, [], {}, 0, "ENFORCE", " enforce"])
def test_re_explicit_null_and_nonstring_text_f4_fail_closed_before_send(
    tmp_path, monkeypatch, capsys, endpoint, bad_mode
):
    vault, raw = _vault(tmp_path)
    _setup_propose(vault, monkeypatch, endpoint=endpoint, mode_present=True, mode=bad_mode)
    raw.write_text("canary@example.com\n", encoding="utf-8")
    calls = _install_transport(monkeypatch, [_proposal("never")])

    with pytest.raises(controls.PolicyError, match="text_f4"):
        controls.load_policy()
    with pytest.raises(ProposeInputError, match="text_f4"):
        propose_from_raw(raw, vault)
    rc = cli.main(["propose", str(raw), "--vault", str(vault), "--profile", "test", "--json"])
    assert rc == 2
    assert calls == []
    assert "text_f4" in capsys.readouterr().err


def test_re_fullwidth_and_dotted_pii_masked_preserving_dates_times_and_versions(tmp_path, monkeypatch):
    vault, raw = _vault(tmp_path)
    _setup_propose(vault, monkeypatch, endpoint=REMOTE)
    body = (
        "请联系zhang＠example.com或１３８００１３８０００谢谢\n"
        "10:30 415.555.0199\n"
        "2026-12-15 （415）555-0199\n"
        "全角固话 （０１０）１２３４－５６７８ 与点分 ４１５．５５５．０１９９\n"
        "保留版本 10.5.141.222 与地址 192.168.100.200 与 v0.6.1\n"
    )
    raw.write_text(body, encoding="utf-8")
    calls = _install_transport(monkeypatch, [_proposal("re-pii")])
    propose_from_raw(raw, vault)
    outbound = calls[0]["messages"][0]["content"]

    for canary in [
        "zhang＠example.com",
        "１３８００１３８０００",
        "415.555.0199",
        "（415）555-0199",
        "（０１０）１２３４－５６７８",
        "４１５．５５５．０１９９",
    ]:
        assert canary not in outbound, f"full-width/dotted PII leaked: {canary!r}"

    assert "请联系[REDACTED_EMAIL]或[REDACTED_PHONE]谢谢" in outbound
    assert "10:30 [REDACTED_PHONE]" in outbound
    assert "2026-12-15 [REDACTED_PHONE]" in outbound
    assert "保留版本 10.5.141.222 与地址 192.168.100.200 与 v0.6.1" in outbound


@pytest.mark.parametrize("location", ["local", "external"])
def test_re_text_f4_in_toml_profile_is_rejected_never_silently_ignored(tmp_path, monkeypatch, capsys, location):
    vault, raw = _vault(tmp_path)
    meta = _setup_propose(vault, monkeypatch, endpoint=LOOPBACK)
    conf = meta / "config.toml"
    conf.write_text(conf.read_text(encoding="utf-8") + 'text_f4 = "enforce"\n', encoding="utf-8")
    if location == "external":
        ext = tmp_path / "external.toml"
        conf.rename(ext)
        monkeypatch.setenv("OCTOPUS_KB_CONFIG", str(ext))
    raw.write_text("canary@example.com\n", encoding="utf-8")
    calls = _install_transport(monkeypatch, [_proposal("never")])

    with pytest.raises(config.ConfigError, match="set text_f4 in OCTOPUS_KB_MODEL_POLICY"):
        config.load_config(vault)
    with pytest.raises(ProposeInputError, match="set text_f4 in OCTOPUS_KB_MODEL_POLICY"):
        propose_from_raw(raw, vault, profile_name="test")
    rc = cli.main(["propose", str(raw), "--vault", str(vault), "--profile", "test", "--json"])
    assert rc == 2
    assert "set text_f4 in OCTOPUS_KB_MODEL_POLICY" in capsys.readouterr().err
    assert calls == []


# --- R-F: Non-finite numeric rules and YAML constructor errors ---


@pytest.mark.parametrize("value", [".nan", ".inf", "-.inf", ".NaN", ".Inf"])
def test_rf_nonfinite_rule_values_rejected_at_load_with_exit_2(tmp_path, capsys, value):
    vault = _seed(tmp_path)
    proposal = _append_log_proposal("p-nan")
    proposal["operations"][0]["confidence"] = 0.91
    prop_path = _write_proposal(vault, proposal)
    rules_path = vault / ".octopus-kb" / "rules.yaml"
    rules_path.parent.mkdir(parents=True, exist_ok=True)
    rules_path.write_text(
        "version: 1\nrules:\n"
        "  - id: local.stop\n"
        "    applies_to: [append_log]\n"
        f"    check: {{any_op_confidence_below: {value}}}\n"
        "    verdict: reject\n"
        "    reason_template: blocked\n",
        encoding="utf-8",
    )

    with pytest.raises(RuleSchemaError):
        load_rules(apply_mod._builtins_rules_path(), rules_path)
    with pytest.raises(apply_mod.ValidateInputError):
        apply_mod.validate_proposal_file(prop_path, vault, apply=False)
    with pytest.raises(apply_mod.ValidateInputError):
        apply_mod.validate_proposal_file(prop_path, vault, apply=True)
    assert cli.main(["validate", str(prop_path), "--vault", str(vault)]) == 2
    assert capsys.readouterr().err.strip()
    assert (vault / "wiki" / "LOG.md").read_bytes() == b"# Log\n"


@pytest.mark.parametrize("bad_yaml", ["rules: [2026-02-31]", "rules: [2026-13-12]", "rules: [!!int foo]"])
def test_rf_yaml_constructor_errors_become_validate_input_error_exit_2(tmp_path, capsys, bad_yaml):
    vault = _seed(tmp_path)
    prop_path = _write_proposal(vault, _append_log_proposal("p-ctor"))
    rules_path = vault / ".octopus-kb" / "rules.yaml"
    rules_path.parent.mkdir(parents=True, exist_ok=True)
    rules_path.write_text("version: 1\n" + bad_yaml + "\n", encoding="utf-8")

    with pytest.raises(apply_mod.ValidateInputError):
        apply_mod.validate_proposal_file(prop_path, vault)
    assert cli.main(["validate", str(prop_path), "--vault", str(vault)]) == 2
    assert capsys.readouterr().err.strip()
    assert (vault / "wiki" / "LOG.md").read_bytes() == b"# Log\n"


# --- R-G: Inbox review equals accept (full test matrix + guarded read error) ---


def test_rg_review_matrix_approval_forwards_cli_flag_and_predicts_accept(
    world, monkeypatch, tmp_path, capsys  # noqa: F811
):
    vault, reviewer, _ = world
    _seed_wiki(vault)
    built, _, page = _activate_partial(vault, reviewer)
    proposed = _propose(monkeypatch, vault, page)
    proposal = json.loads((vault / proposed.path).read_text(encoding="utf-8"))
    proposal["operations"][0]["confidence"] = 0.5
    inbox_file = vault / ".octopus-kb" / "inbox" / f"{proposal['id']}.json"
    inbox_file.parent.mkdir(parents=True, exist_ok=True)
    inbox_file.write_text(json.dumps(proposal), encoding="utf-8")
    approval_path = tmp_path / "approval.json"
    approval_path.write_text(json.dumps(built["approval"]), encoding="utf-8")

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(lineage, "datetime", FixedClock)

    # Without approval: review predicts approval_required rejection
    before = _snapshot(vault)
    assert cli.main(["inbox", "--vault", str(vault), "--review", proposal["id"], "--json"]) == 0
    rev_no_ap = json.loads(capsys.readouterr().out)
    assert _snapshot(vault) == before
    assert rev_no_ap["status"] == "rejected"
    assert rev_no_ap["message"] == "approval_required"
    assert rev_no_ap["preflight"]["status"] == "rejected"

    # With --approval: review predicts pass and stays read-only, then --accept applies
    args = ["inbox", "--vault", str(vault), "--review", proposal["id"], "--approval", str(approval_path), "--json"]
    assert cli.main(args) == 0
    rev_with_ap = json.loads(capsys.readouterr().out)
    assert _snapshot(vault) == before
    assert rev_with_ap.get("message") is None
    assert rev_with_ap["preflight"]["status"] == "pass"

    assert cli.main(args + ["--accept"]) == 0
    accepted = json.loads(capsys.readouterr().out)
    assert accepted["status"] == "applied"


def test_rg_review_matrix_open_transaction_blocks_review_and_accept_with_exit_2(tmp_path, monkeypatch, capsys):
    vault = _seed(tmp_path)
    p1 = _append_log_proposal("p1")
    p2 = dict(p1, id="p2")
    inbox_file = vault / ".octopus-kb" / "inbox" / "p2.json"
    inbox_file.parent.mkdir(parents=True, exist_ok=True)
    inbox_file.write_text(json.dumps(p2), encoding="utf-8")

    def fail_mark_applied(*args, **kwargs):
        raise OSError("simulated interrupt")

    monkeypatch.setattr(audit, "mark_applied", fail_mark_applied)
    with pytest.raises((OSError, apply_mod.ValidateRuntimeError)):
        apply_mod.apply_proposal(vault, p1)
    assert audit.find_open_transaction(vault) is not None

    before = _snapshot(vault)
    rev = inbox.review_inbox(vault, "p2")
    assert _snapshot(vault) == before
    assert rev["status"] == "blocked_open_transaction"
    assert rev["open_transaction"]["proposal_id"] == "p1"
    assert rev["preflight"]["status"] == "blocked_open_transaction"
    assert "vault_has_open_transaction:p1" in rev["message"]

    rc_review = cli.main(["inbox", "--vault", str(vault), "--review", "p2", "--json"])
    assert rc_review == 2
    rev_cli = json.loads(capsys.readouterr().out)
    assert rev_cli["open_transaction"]["proposal_id"] == "p1"

    rc_accept = cli.main(["inbox", "--vault", str(vault), "--review", "p2", "--accept", "--json"])
    assert rc_accept == 2
    assert "vault_has_open_transaction:p1" in capsys.readouterr().err


def test_rg_review_matrix_already_applied_missing_target_and_ok(tmp_path, capsys):
    # Case 1: already applied
    v_applied = _seed(tmp_path / "applied")
    p_create = _append_log_proposal("p-create")
    p_create["operations"] = [_create_op("wiki/New.md")]
    i_applied = v_applied / ".octopus-kb" / "inbox" / "p-create.json"
    i_applied.parent.mkdir(parents=True, exist_ok=True)
    i_applied.write_text(json.dumps(p_create), encoding="utf-8")
    assert apply_mod.apply_proposal(v_applied, p_create).status == "applied"

    before = _snapshot(v_applied)
    rev_applied = inbox.review_inbox(v_applied, "p-create")
    assert _snapshot(v_applied) == before
    assert rev_applied["status"] == "already_applied"
    assert rev_applied["preflight"]["status"] == "already_applied"
    acc_applied = inbox.accept_inbox(v_applied, "p-create")
    assert acc_applied.status == "already_applied"

    # Case 2: missing target
    v_miss = _seed(tmp_path / "missing")
    p_miss = _append_log_proposal("p-miss")
    p_miss["operations"] = [_add_alias_op("wiki/absent.md")]
    i_miss = v_miss / ".octopus-kb" / "inbox" / "p-miss.json"
    i_miss.parent.mkdir(parents=True, exist_ok=True)
    i_miss.write_text(json.dumps(p_miss), encoding="utf-8")

    before_miss = _snapshot(v_miss)
    rev_miss = inbox.review_inbox(v_miss, "p-miss")
    assert _snapshot(v_miss) == before_miss
    assert rev_miss["status"] == "rejected"
    assert rev_miss["preflight"]["status"] == "rejected"
    assert "target_missing:wiki/absent.md" in rev_miss["message"]
    acc_miss = inbox.accept_inbox(v_miss, "p-miss")
    assert acc_miss.status == "rejected"
    assert acc_miss.message == rev_miss["message"]

    # Case 3: ok (overridable defer predicts pass, accept applies)
    v_ok = _seed(tmp_path / "ok")
    p_ok = _append_log_proposal("p-ok")
    p_ok["operations"][0]["confidence"] = 0.5
    i_ok = v_ok / ".octopus-kb" / "inbox" / "p-ok.json"
    i_ok.parent.mkdir(parents=True, exist_ok=True)
    i_ok.write_text(json.dumps(p_ok), encoding="utf-8")

    before_ok = _snapshot(v_ok)
    assert cli.main(["inbox", "--vault", str(v_ok), "--review", "p-ok", "--json"]) == 0
    rev_ok = json.loads(capsys.readouterr().out)
    assert _snapshot(v_ok) == before_ok
    assert rev_ok["current_verdict"] == "defer"
    assert rev_ok["preflight"]["status"] == "pass"

    assert cli.main(["inbox", "--vault", str(v_ok), "--review", "p-ok", "--accept", "--json"]) == 0
    acc_ok = json.loads(capsys.readouterr().out)
    assert acc_ok["status"] == "applied"


def test_rg_review_read_error_reports_exit_1_instead_of_traceback(tmp_path, monkeypatch, capsys):
    vault = _seed(tmp_path)
    p = _append_log_proposal("p-io")
    i_file = vault / ".octopus-kb" / "inbox" / "p-io.json"
    i_file.parent.mkdir(parents=True, exist_ok=True)
    i_file.write_text(json.dumps(p), encoding="utf-8")

    def broken(store):
        raise OSError(5, "vault read")

    monkeypatch.setattr(apply_mod.ObsidianStore, "list_page_records", broken)
    with pytest.raises(apply_mod.ValidateRuntimeError, match="vault read"):
        inbox.review_inbox(vault, "p-io")
    assert cli.main(["inbox", "--vault", str(vault), "--review", "p-io"]) == 1
    assert "vault read" in capsys.readouterr().err
