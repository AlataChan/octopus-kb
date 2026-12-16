import hashlib
import io
import json
import sys
from pathlib import Path


_RAW_SOURCE_BYTES = b"source\n"
_RAW_SOURCE_SHA = hashlib.sha256(_RAW_SOURCE_BYTES).hexdigest()


def _seed(tmp_path: Path) -> Path:
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / "raw").mkdir(parents=True)
    (vault / "raw" / "x.md").write_bytes(_RAW_SOURCE_BYTES)
    (vault / "AGENTS.md").write_text("# Schema\n", encoding="utf-8")
    (vault / "wiki" / "INDEX.md").write_text("# Index\n", encoding="utf-8")
    (vault / "wiki" / "LOG.md").write_text("# Log\n", encoding="utf-8")
    return vault


def _medium_conf_proposal():
    return {
        "id": "pd1",
        "created_at": "2026-04-18T00:00:00+00:00",
        "source": {"kind": "raw_file", "path": "raw/x.md", "sha256": _RAW_SOURCE_SHA},
        "produced_by": {"provider_profile": "p", "model": "m", "prompt_version": "p@x"},
        "operations": [
            {
                "op": "append_log",
                "path": "wiki/LOG.md",
                "entry": "2026-04-18: medium",
                "rationale": "r",
                "confidence": 0.5,
            }
        ],
        "status": "pending",
    }


def _hard_reject_proposal():
    return {
        "id": "pe1",
        "created_at": "2026-04-18T00:00:00+00:00",
        "source": {"kind": "raw_file", "path": "raw/x.md", "sha256": "a" * 64},
        "produced_by": {"provider_profile": "p", "model": "m", "prompt_version": "p@x"},
        "operations": [
            {
                "op": "append_log",
                "path": "../escape.md",
                "entry": "x",
                "rationale": "r",
                "confidence": 0.95,
            }
        ],
        "status": "pending",
    }


def _write_to_inbox(vault: Path, proposal: dict) -> Path:
    inbox = vault / ".octopus-kb" / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    path = inbox / f"{proposal['id']}.json"
    path.write_text(json.dumps(proposal), encoding="utf-8")
    return path


def test_inbox_list_emits_deferred_proposals_json(tmp_path):
    vault = _seed(tmp_path)
    _write_to_inbox(vault, _medium_conf_proposal())
    from octopus_kb_compound.cli import main

    buf = io.StringIO()
    original = sys.stdout
    sys.stdout = buf
    try:
        rc = main(["inbox", "--vault", str(vault), "--list", "--json"])
    finally:
        sys.stdout = original

    assert rc == 0
    data = json.loads(buf.getvalue())
    assert data["count"] == 1
    assert data["deferred"][0]["id"] == "pd1"


def test_inbox_review_shows_validator_verdicts(tmp_path):
    vault = _seed(tmp_path)
    _write_to_inbox(vault, _medium_conf_proposal())
    from octopus_kb_compound.cli import main

    buf = io.StringIO()
    original = sys.stdout
    sys.stdout = buf
    try:
        rc = main(["inbox", "--vault", str(vault), "--review", "pd1", "--json"])
    finally:
        sys.stdout = original

    assert rc == 0
    data = json.loads(buf.getvalue())
    assert data["proposal_id"] == "pd1"
    assert data["current_verdict"] == "defer"
    assert any(r["rule_id"] == "confidence.tier_gate_defer" for r in data["rule_results"])


def test_inbox_accept_applies_when_only_overridable_defers_block(tmp_path):
    vault = _seed(tmp_path)
    _write_to_inbox(vault, _medium_conf_proposal())
    from octopus_kb_compound.cli import main

    rc = main(["inbox", "--vault", str(vault), "--review", "pd1", "--accept"])

    assert rc == 0
    assert "2026-04-18: medium" in (vault / "wiki" / "LOG.md").read_text(encoding="utf-8")
    audit = list((vault / ".octopus-kb" / "audit").glob("pd1.a*.json"))
    assert audit, "audit entry must be written after override-apply"
    entry = json.loads(audit[0].read_text(encoding="utf-8"))
    assert "confidence.tier_gate_defer" in entry["override"]["overridden_rules"]
    assert not (vault / ".octopus-kb" / "inbox" / "pd1.json").exists()


def test_inbox_accept_still_blocked_by_hard_reject(tmp_path):
    vault = _seed(tmp_path)
    _write_to_inbox(vault, _hard_reject_proposal())
    from octopus_kb_compound.cli import main

    rc = main(["inbox", "--vault", str(vault), "--review", "pe1", "--accept", "--json"])

    assert rc == 0
    rejections = list((vault / ".octopus-kb" / "rejections").glob("*pe1.json"))
    assert rejections
    assert "# Log" == (vault / "wiki" / "LOG.md").read_text(encoding="utf-8").rstrip()
    assert not (vault / ".octopus-kb" / "inbox" / "pe1.json").exists()


def test_inbox_reject_moves_to_rejections_with_reason(tmp_path):
    vault = _seed(tmp_path)
    _write_to_inbox(vault, _medium_conf_proposal())
    from octopus_kb_compound.cli import main

    rc = main(
        [
            "inbox",
            "--vault",
            str(vault),
            "--review",
            "pd1",
            "--reject",
            "--reason",
            "out of scope",
        ]
    )

    assert rc == 0
    rejections = list((vault / ".octopus-kb" / "rejections").glob("*pd1.json"))
    assert rejections
    entry = json.loads(rejections[0].read_text(encoding="utf-8"))
    assert entry["reason"] == "out of scope"
    assert entry["source"] == "human_rejected"
    assert not (vault / ".octopus-kb" / "inbox" / "pd1.json").exists()


def _defer_via_validate(vault: Path) -> Path:
    """Use the real writer; hand-seeding a bare proposal missed this regression."""
    from octopus_kb_compound.apply import validate_proposal_file

    proposal = _medium_conf_proposal()
    directory = vault / ".octopus-kb" / "proposals"
    directory.mkdir(parents=True)
    path = directory / f"{proposal['id']}.json"
    path.write_text(json.dumps(proposal), encoding="utf-8")
    assert validate_proposal_file(path, vault, apply=True).status == "deferred"
    return vault / ".octopus-kb" / "inbox" / f"{proposal['id']}.json"


def test_validate_generated_inbox_can_be_reviewed_without_mutation(tmp_path, capsys):
    from octopus_kb_compound.cli import main

    vault = _seed(tmp_path)
    inbox_path = _defer_via_validate(vault)
    before = inbox_path.read_bytes()
    assert main(["inbox", "--vault", str(vault), "--list", "--json"]) == 0
    listing = json.loads(capsys.readouterr().out)
    assert listing["deferred"][0]["reason"] == "an operation has confidence in [0.4, 0.7)"

    assert main(["inbox", "--vault", str(vault), "--review", "pd1", "--json"]) == 0
    review = json.loads(capsys.readouterr().out)
    assert review["current_verdict"] == "defer"
    assert {r["rule_id"] for r in review["rule_results"]} == {"confidence.tier_gate_defer"}
    assert inbox_path.read_bytes() == before


def test_validate_generated_inbox_accept_applies_and_preserves_override_audit(tmp_path, capsys):
    from octopus_kb_compound.cli import main

    vault = _seed(tmp_path)
    inbox_path = _defer_via_validate(vault)
    proposal_path = vault / ".octopus-kb" / "proposals" / "pd1.json"
    original_proposal = proposal_path.read_bytes()

    assert main(["inbox", "--vault", str(vault), "--review", "pd1", "--accept", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "applied"
    assert (vault / "wiki" / "LOG.md").read_text().count("2026-04-18: medium") == 1
    audit = json.loads((vault / result["audit_path"]).read_text())
    assert audit["status"] == "applied"
    assert audit["override"]["overridden_rules"] == ["confidence.tier_gate_defer"]
    assert not inbox_path.exists()
    assert proposal_path.read_bytes() == original_proposal


def test_validate_generated_inbox_accept_rechecks_hard_path_rule(tmp_path, capsys):
    from octopus_kb_compound.cli import main

    vault = _seed(tmp_path)
    inbox_path = _defer_via_validate(vault)
    record = json.loads(inbox_path.read_text())
    record["operations"][0]["path"] = "../escape.md"
    inbox_path.write_text(json.dumps(record), encoding="utf-8")

    assert main(["inbox", "--vault", str(vault), "--review", "pd1", "--accept", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "rejected"
    assert "safety.path_escape" in {r["rule_id"] for r in result["rule_results"]}
    assert "schema.proposal_invalid" not in {r["rule_id"] for r in result["rule_results"]}
    assert not (tmp_path / "escape.md").exists()
    assert "medium" not in (vault / "wiki" / "LOG.md").read_text()


def test_validate_generated_inbox_does_not_hide_unknown_proposal_fields(tmp_path, capsys):
    from octopus_kb_compound.cli import main

    vault = _seed(tmp_path)
    inbox_path = _defer_via_validate(vault)
    record = json.loads(inbox_path.read_text())
    record["unexpected_proposal_field"] = "must remain invalid"
    inbox_path.write_text(json.dumps(record), encoding="utf-8")

    assert main(["inbox", "--vault", str(vault), "--review", "pd1", "--accept", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "rejected"
    assert "schema.proposal_invalid" in {r["rule_id"] for r in result["rule_results"]}
    assert "medium" not in (vault / "wiki" / "LOG.md").read_text()
