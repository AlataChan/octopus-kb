"""Tier A round-2 regression tests for should-fix items #7–#12."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

import octopus_kb_compound.apply as a
from octopus_kb_compound import audit, inbox
from tests.test_a2_create_and_write_containment import _create_op
from tests.test_apply import _append_log_proposal, _seed, _write_proposal


REPO_ROOT = Path(__file__).resolve().parents[1]


def _start(tmp_path):
    v = _seed(tmp_path)
    return v, v / ".octopus-kb", _append_log_proposal()


# --- #7: relative vault in public apply_proposal API ---


def test_relative_public_api(tmp_path, monkeypatch):
    v, k, p = _start(tmp_path)
    monkeypatch.chdir(v.parent)

    res = a.apply_proposal(Path("vault"), p)
    assert res.status == "applied"
    assert audit.find_entry(v, "p1") is not None
    assert "2026-04-18: hello" in (v / "wiki" / "LOG.md").read_text(encoding="utf-8")


# --- #8: lock guard keyed by (st_dev, st_ino) + hardlink lock refusal ---


def test_lock_alias(tmp_path):
    v, k, _ = _start(tmp_path)
    other = tmp_path / "other"
    for root in (v, other):
        (root / ".octopus-kb" / "locks").mkdir(parents=True)
    lock = k / "locks" / "apply.lock"
    lock.touch()
    os.link(lock, other / ".octopus-kb" / "locks" / "apply.lock")

    with pytest.raises(a.ValidateInputError, match=r"control_tree_unsafe:\.octopus-kb/locks/apply\.lock"):
        with a._vault_apply_lock(v):
            pass


def test_lock_alias_case(tmp_path):
    v, k, _ = _start(tmp_path)
    other = v.with_name("VAULT")
    if not other.is_dir():
        pytest.skip("case-sensitive root")
    if v.resolve() == other.resolve():
        pytest.skip("case normalized paths")

    src = """import signal, sys
from pathlib import Path
import octopus_kb_compound.apply as a
def timeout(*args): raise TimeoutError()
signal.signal(signal.SIGALRM, timeout)
with a._vault_apply_lock(Path(sys.argv[1])):
    signal.setitimer(signal.ITIMER_REAL, 0.5)
    try:
        a.recover_proposal('p1', Path(sys.argv[2]))
    except TimeoutError:
        print('flock timeout')
    except a.ValidateRuntimeError as exc:
        print('guard triggered:', exc)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
"""
    r = subprocess.run(
        [sys.executable, "-c", src, str(v), str(other)],
        capture_output=True,
        text=True,
        timeout=7,
    )
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert "guard triggered: vault_lock_already_held" in r.stdout, (r.stdout, r.stderr)


# --- #9: single evaluation in accept_inbox + unified hard-reject terminal handler ---


def test_no_double_evaluation_validate_but_inbox_twice(tmp_path):
    v, k, p = _start(tmp_path)
    p["operations"][0]["confidence"] = 0.5
    with (
        patch.object(a, "evaluate_chain", wraps=a.evaluate_chain) as apply_eval,
        patch.object(inbox, "evaluate_chain", wraps=inbox.evaluate_chain) as inbox_eval,
    ):
        assert a.validate_proposal_file(_write_proposal(v, p), v, apply=True).status == "deferred"
        assert apply_eval.call_count == 1
        assert inbox_eval.call_count == 0

        assert inbox.accept_inbox(v, "p1").status == "applied"
        # accept_inbox evaluates the rule chain ONCE inside apply under the lock
        assert apply_eval.call_count == 2
        assert inbox_eval.call_count == 0


def test_second_inbox_reject(tmp_path):
    v, k, p = _start(tmp_path)
    p["operations"] = [_create_op("wiki/New.md", confidence=0.5)]
    assert a.validate_proposal_file(_write_proposal(v, p), v, apply=True).status == "deferred"

    real_apply = inbox._apply_locked

    def user_creates_target_before_apply(*args, **kwargs):
        (v / "wiki" / "New.md").write_bytes(b"user page")
        return real_apply(*args, **kwargs)

    with patch.object(inbox, "_apply_locked", user_creates_target_before_apply):
        result = inbox.accept_inbox(v, "p1")

    assert result.status == "rejected"
    assert result.verdict == "reject"
    # Hard reject goes to rejections/ and unlinks inbox item with NO retry state left behind
    assert (k / "rejections" / "p1.json").is_file()
    assert not (k / "inbox" / "p1.json").exists()
    assert (v / "wiki" / "New.md").read_bytes() == b"user page"


# --- #10: reject_inbox directory durability ordering ---


def test_inbox_rejection_unsynced(tmp_path):
    v, k, p = _start(tmp_path)
    p["operations"][0]["confidence"] = 0.5
    assert a.validate_proposal_file(_write_proposal(v, p), v, apply=True).status == "deferred"
    inbox_file = k / "inbox" / "p1.json"
    orig_fsync = os.fsync
    orig_unlink = Path.unlink
    events: list[tuple[str, int | str]] = []

    def trace_fsync(fd):
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            events.append(("dir_fsync", st.st_ino))
        return orig_fsync(fd)

    def trace_unlink(self, *args, **kwargs):
        if self == inbox_file:
            events.append(("unlink_inbox", self.name))
        return orig_unlink(self, *args, **kwargs)

    with patch.object(os, "fsync", trace_fsync), patch.object(Path, "unlink", trace_unlink):
        res = inbox.reject_inbox(v, "p1", "test")

    assert res["status"] == "rejected"
    assert (k / "rejections" / "p1.json").is_file()
    assert not inbox_file.exists()

    rej_ino = (k / "rejections").stat().st_ino
    inbox_ino = (k / "inbox").stat().st_ino
    unlink_idx = events.index(("unlink_inbox", "p1.json"))
    rej_sync_indices = [i for i, e in enumerate(events) if e == ("dir_fsync", rej_ino)]
    inbox_sync_indices = [i for i, e in enumerate(events) if e == ("dir_fsync", inbox_ino)]
    assert rej_sync_indices and min(rej_sync_indices) < unlink_idx
    assert inbox_sync_indices and max(inbox_sync_indices) > unlink_idx


# --- #11: complex / unhashable YAML mapping keys defer cleanly ---


def test_yaml_sequence_key(tmp_path):
    v, k, p = _start(tmp_path)
    target = v / "wiki" / "LOG.md"
    raw = b"---\ntitle: Log\n? [one, two]\n: example\n---\nbody\n"
    target.write_bytes(raw)
    p["operations"] = [
        {
            "op": "add_alias",
            "target_page": "wiki/LOG.md",
            "alias": "alt",
            "confidence": 1,
            "rationale": "test",
        }
    ]

    res = a.validate_proposal_file(_write_proposal(v, p), v, apply=True)
    assert res.status == "deferred"
    assert res.message == "frontmatter_not_round_trippable"
    assert target.read_bytes() == raw

    # Also verify nested mapping key defers cleanly without TypeError
    raw_map = b"---\ntitle: Log\n? {a: 1}\n: example\n---\nbody\n"
    target.write_bytes(raw_map)
    p2 = _append_log_proposal("p2")
    p2["operations"] = list(p["operations"])
    res2 = a.validate_proposal_file(_write_proposal(v, p2), v, apply=True)
    assert res2.status == "deferred"
    assert res2.message == "frontmatter_not_round_trippable"
    assert target.read_bytes() == raw_map


# --- #12: wheel-build test does not pollute repository root ---


def test_wheel_pollution(tmp_path):
    work = tmp_path / "isolated"
    work.mkdir()
    for name in ("src", "tests", "schemas", "prompts"):
        shutil.copytree(
            REPO_ROOT / name,
            work / name,
            ignore=shutil.ignore_patterns("*.egg-info", "__pycache__", "*.pyc"),
        )
    for name in ("README.md", "LICENSE", "pyproject.toml"):
        if (REPO_ROOT / name).exists():
            shutil.copy2(REPO_ROOT / name, work / name)

    env = dict(
        os.environ,
        PYTHONPATH=str(work / "src"),
        PIP_DISABLE_PIP_VERSION_CHECK="1",
        PYTHONDONTWRITEBYTECODE="1",
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-q",
            "tests/test_a6_packaging_and_ci.py::test_built_wheel_contains_all_runtime_resources",
        ],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert not (work / "build").exists(), "wheel test polluted isolated root with build/"
    assert list((work / "src").glob("*.egg-info")) == [], "wheel test polluted src/ with *.egg-info"

    ruff_bin = shutil.which("ruff")
    if ruff_bin:
        lint = subprocess.run(
            [ruff_bin, "check", "--select", "F", "."],
            cwd=work,
            env=env,
            capture_output=True,
            text=True,
        )
        assert lint.returncode == 0, (lint.stdout, lint.stderr)
