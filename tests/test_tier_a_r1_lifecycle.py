"""Tier A round-1 regression tests for B6–B8:
- B6: stale pre-image re-check immediately before target replace/create (+ test_wiki_swap xfail)
- B7: accept_inbox checks audit state under lock before evaluating rules
- B8: apply_proposal evaluates rule chain under lock on every attempt; caller verdict cannot skip hard reject
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

import octopus_kb_compound.apply as a
from octopus_kb_compound import audit
from octopus_kb_compound.adapters.obsidian import store
from octopus_kb_compound.inbox import accept_inbox
from octopus_kb_compound.validators.declarative import Verdict
from tests.test_a2_create_and_write_containment import _create_op
from tests.test_apply import _append_log_proposal, _seed, _write_proposal


def _start(tmp_path):
    v = _seed(tmp_path)
    return v, v / ".octopus-kb", _append_log_proposal()


# --- B6: stale pre-image recheck & documented wiki swap limitation ---


def test_stale_ordinary_edit(tmp_path):
    v, k, p = _start(tmp_path)
    target = v / "wiki" / "LOG.md"
    orig = store.ObsidianStore.apply_ops

    def concurrent(self, *args, **kwargs):
        target.write_bytes(b"edited during apply")
        return orig(self, *args, **kwargs)

    with patch.object(store.ObsidianStore, "apply_ops", concurrent):
        with pytest.raises(a.ValidateRuntimeError, match="stale_pre_image"):
            a.apply_proposal(v, p)

    assert target.read_bytes() == b"edited during apply"
    entry_path = audit.find_entry(v, "p1")
    assert entry_path is not None
    assert json.loads(entry_path.read_text(encoding="utf-8"))["status"] == "pending"
    assert (k / "txn" / "p1.a1" / "backup" / "wiki" / "LOG.md").is_file()


@pytest.mark.xfail(reason="out of threat model: hostile concurrent directory swap")
def test_wiki_swap(tmp_path):
    v, k, p = _start(tmp_path)
    target = v / "wiki" / "sub"
    target.mkdir()
    p["operations"][0]["path"] = "wiki/sub/LOG.md"
    (target / "LOG.md").write_bytes(b"start")
    raw_canary = v / "raw" / "LOG.md"
    raw_canary.write_bytes(b"raw")
    real = os.replace

    def concurrent(src, dest, *args, **kwargs):
        if Path(dest) == target / "LOG.md":
            target.rename(v / "wiki" / "saved")
            target.symlink_to(v / "raw")
        return real(src, dest, *args, **kwargs)

    with patch.object(os, "replace", concurrent):
        a.apply_proposal(v, p)
    assert raw_canary.read_bytes() == b"raw"


# --- B7: inbox retry vs pending / applied ---


def test_pending_create_inbox(tmp_path):
    v, k, p = _start(tmp_path)
    p["operations"] = [_create_op("wiki/Fresh.md", confidence=0.5)]
    assert a.validate_proposal_file(_write_proposal(v, p), v, apply=True).status == "deferred"

    with patch.object(audit, "mark_applied", side_effect=OSError("injected")), pytest.raises(
        a.ValidateRuntimeError
    ):
        accept_inbox(v, "p1")

    with pytest.raises(a.ValidateInputError, match="recover"):
        accept_inbox(v, "p1")

    assert (k / "inbox" / "p1.json").is_file()
    assert not (k / "rejections" / "p1.json").exists()

    assert a.recover_proposal("p1", v).status == "rolled_back"
    assert not (v / "wiki" / "Fresh.md").exists()

    # Retry succeeds as attempt 2 and removes inbox item
    retried = accept_inbox(v, "p1")
    assert retried.status == "applied"
    assert (v / "wiki" / "Fresh.md").is_file()
    assert not (k / "inbox" / "p1.json").exists()


def test_hard_reject_after_success(tmp_path):
    v, k, p = _start(tmp_path)
    p["operations"] = [_create_op("wiki/Fresh.md", confidence=0.5)]
    assert a.validate_proposal_file(_write_proposal(v, p), v, apply=True).status == "deferred"
    inbox_path = k / "inbox" / "p1.json"
    saved_inbox = inbox_path.read_bytes()

    # Simulate already-applied proposal with leftover inbox record (e.g. crash before unlink)
    assert accept_inbox(v, "p1").status == "applied"
    inbox_path.write_bytes(saved_inbox)

    res = accept_inbox(v, "p1")
    assert res.status == "already_applied"
    assert res.message is None
    assert not inbox_path.exists()
    assert not (k / "rejections" / "p1.json").exists()


# --- B8: rules evaluated on every apply, including direct D8 retries ---


def test_retry_rule_bypass(tmp_path):
    v, k, p = _start(tmp_path)
    log_before = (v / "wiki" / "LOG.md").read_bytes()
    p["operations"][0]["confidence"] = 0.1
    real = a.validate_proposal_file(_write_proposal(v, p), v, apply=True)
    assert real.verdict == "reject"

    f = audit.write_pending(
        v,
        "p1",
        dict(created=[], modified=[], staging_path=".octopus-kb/txn/p1", file_hashes={}),
        p["source"],
    )
    audit.mark_rolled_back(f)

    direct = a.apply_proposal(v, p)
    assert direct.status == "rejected"
    assert direct.verdict == "reject"
    assert audit.entry_attempt(audit.find_entry(v, "p1")) == 1
    assert (v / "wiki" / "LOG.md").read_bytes() == log_before

    # Caller-supplied passing verdict or fake override cannot skip a hard reject
    forged = Verdict(final="pass", rule_results=[], overridden_rules=["confidence.tier_gate_reject"])
    bypass = a.apply_proposal(
        v,
        p,
        verdict=forged,
        override={"overridden_rules": ["confidence.tier_gate_reject"]},
    )
    assert bypass.status == "rejected"
    assert bypass.verdict == "reject"
    assert audit.entry_attempt(audit.find_entry(v, "p1")) == 1
    assert (v / "wiki" / "LOG.md").read_bytes() == log_before


def test_digest_unchanged_input_check(tmp_path):
    v, k, p = _start(tmp_path)
    p["operations"] = [_create_op("wiki/concepts/Later.md", title="Same Change")]
    path = _write_proposal(v, p)
    with patch.object(audit, "mark_applied", side_effect=OSError("injected")), pytest.raises(
        a.ValidateRuntimeError
    ):
        a.validate_proposal_file(path, v, apply=True)
    assert a.recover_proposal("p1", v).status == "rolled_back"
    assert not (v / "wiki" / "concepts" / "Later.md").exists()

    p["operations"][0]["confidence"] = 0.1
    assert a.validate_proposal_file(_write_proposal(v, p), v, apply=True).verdict == "reject"

    direct = a.apply_proposal(v, p)
    assert direct.status == "rejected"
    assert direct.verdict == "reject"
    assert not (v / "wiki" / "concepts" / "Later.md").exists()
    assert audit.entry_attempt(audit.find_entry(v, "p1")) == 1
