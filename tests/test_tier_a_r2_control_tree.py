"""Tier A round-2 regression tests for M1 (control-tree integrity check)."""

from __future__ import annotations

import json
import os
from unittest.mock import patch

import pytest

import octopus_kb_compound.apply as a
from octopus_kb_compound import audit
from octopus_kb_compound.lineage import record_apply
from octopus_kb_compound.propose import ProposeInputError, propose_from_part, propose_from_raw
from tests.test_apply import _append_log_proposal, _seed
from tests.test_phase1c_controls import _install_transport, _proposal
from tests.test_phase1c_r3_budget_attempts import _allow_default_endpoint
from tests.test_phase2a_lineage import _activate_partial, _propose, _seed_wiki, world  # noqa: F401


def _start(tmp_path):
    v = _seed(tmp_path)
    return v, v / ".octopus-kb", _append_log_proposal()


def _fail_mark_applied(v, p):
    with patch.object(audit, "mark_applied", side_effect=OSError("injected")), pytest.raises(
        a.ValidateRuntimeError
    ):
        a.apply_proposal(v, p)
    return audit.find_entry(v, p["id"])


@pytest.mark.parametrize("hardlink", [True, False])
def test_apply_log_link(tmp_path, hardlink):
    v, k, p = _start(tmp_path)
    k.mkdir()
    raw_file = v / "raw" / "x.md"
    leaf = k / "apply-log.jsonl"
    if hardlink:
        os.link(raw_file, leaf)
    else:
        leaf.symlink_to(raw_file)
    old_raw = raw_file.read_bytes()
    old_log = (v / "wiki" / "LOG.md").read_bytes()

    with pytest.raises(a.ValidateInputError, match=r"control_tree_unsafe:\.octopus-kb/apply-log\.jsonl"):
        a.apply_proposal(v, p)

    assert raw_file.read_bytes() == old_raw
    assert (v / "wiki" / "LOG.md").read_bytes() == old_log
    assert audit.find_entry(v, "p1") is None

    # Direct record_apply call must also refuse symlinks and hard links
    with pytest.raises(a.ValidateInputError, match=r"control_tree_unsafe:\.octopus-kb/apply-log\.jsonl"):
        record_apply(v, "p1", {"kind": "unledgered"}, "applied", attempt=1)
    assert raw_file.read_bytes() == old_raw


@pytest.mark.parametrize("sub", ["proposals", "interpretations"])
def test_propose_redirect(tmp_path, monkeypatch, sub):
    v, k, _ = _start(tmp_path)
    k.mkdir()
    outside = tmp_path / "other"
    outside.mkdir()
    (k / sub).symlink_to(outside)
    _allow_default_endpoint(monkeypatch)
    _install_transport(monkeypatch, [_proposal("ignored")])

    with pytest.raises(ProposeInputError, match=rf"control_tree_unsafe:\.octopus-kb/{sub}"):
        propose_from_raw(v / "raw" / "x.md", v)

    assert list(outside.rglob("*")) == []


def test_propose_from_part_refuses_redirected_control_dir(tmp_path):
    v, k, _ = _start(tmp_path)
    k.mkdir()
    outside = tmp_path / "other"
    outside.mkdir()
    (k / "part-propose").symlink_to(outside)

    with pytest.raises(ProposeInputError, match=r"control_tree_unsafe:\.octopus-kb/part-propose"):
        propose_from_part({"part_digest": "a" * 64, "body": "hello"}, v)

    assert list(outside.rglob("*")) == []


def test_lineage_link(world, monkeypatch):  # noqa: F811
    v, reviewer, _ = world
    _seed_wiki(v)
    _, _, page = _activate_partial(v, reviewer)
    result = _propose(monkeypatch, v, page)
    target = v / ".octopus-kb" / "lineage" / f"{result.proposal_id}.json"
    target.unlink()
    outside = v.parent / "outside"
    outside.write_bytes(b"outside")
    os.link(outside, target)

    with pytest.raises(ProposeInputError, match=r"control_tree_unsafe:\.octopus-kb/lineage/"):
        _propose(monkeypatch, v, page)

    assert outside.read_bytes() == b"outside"


def test_deep_symlink_cleanup(tmp_path):
    v, k, p = _start(tmp_path)
    f = _fail_mark_applied(v, p)
    applied_log = (v / "wiki" / "LOG.md").read_bytes()
    (k / "txn" / "p1.a1" / "new" / "extra").symlink_to(v / "raw")

    with pytest.raises(a.ValidateInputError, match=r"control_tree_unsafe:\.octopus-kb/txn/p1\.a1/new/extra"):
        a.recover_proposal("p1", v)

    # Refusal happened BEFORE touching pages or audit status
    assert json.loads(f.read_text(encoding="utf-8"))["status"] == "pending"
    assert (v / "wiki" / "LOG.md").read_bytes() == applied_log
    assert (k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").is_file()


def test_control_tree_allows_envelope_hardlinks_in_revisions_and_staging(tmp_path):
    v, k, p = _start(tmp_path)
    external = tmp_path / "ev"
    external.write_bytes(b"evidence")
    for exempt in ("revisions", "staging", "activations"):
        d = k / exempt
        d.mkdir(parents=True, exist_ok=True)
        os.link(external, d / "item.bin")

    # Apply must still succeed; revisions/, staging/, activations/ are exempt from M1 refusal
    assert a.apply_proposal(v, p).status == "applied"
