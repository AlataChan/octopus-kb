"""A4 regression tests: propose_from_part digest format and vault containment (R6)."""

from __future__ import annotations

from pathlib import Path

import pytest

from octopus_kb_compound import llm
from octopus_kb_compound.propose import ProposeInputError, propose_from_part
from octopus_kb_compound.resolver import VaultRootError
from tests.test_apply import _seed


def test_v_probe_r6_traversal_digest_leaves_sibling_dirs_and_transport_untouched(tmp_path, monkeypatch):
    vault = _seed(tmp_path)
    canary = vault.parent / "part.md"
    canary.write_text("before", encoding="utf-8")
    new_outside_dir = vault.parent / "newdir"

    transport_calls: list[object] = []

    def spy_transport(*args, **kwargs):
        transport_calls.append((args, kwargs))
        raise AssertionError("transport must not be called")

    monkeypatch.setattr(llm, "_default_transport", lambda: spy_transport)

    bad_digests = [
        "../../../part",
        "../../../newdir/part",
        "../part",
        "a" * 63,
        "a" * 65,
        "A" * 64,
        "g" * 64,
        "a" * 64 + "\n",
        "",
    ]
    for bad in bad_digests:
        with pytest.raises(ProposeInputError):
            propose_from_part({"body": "after", "part_digest": bad}, vault)

    assert canary.read_text(encoding="utf-8") == "before"
    assert not new_outside_dir.exists()
    assert not (vault / ".octopus-kb" / "part-propose").exists()
    assert transport_calls == []


def test_propose_from_part_rejects_symlinked_part_propose_dir_before_write(tmp_path, monkeypatch):
    vault = _seed(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (vault / ".octopus-kb").mkdir(parents=True, exist_ok=True)
    (vault / ".octopus-kb" / "part-propose").symlink_to(outside, target_is_directory=True)

    transport_calls: list[object] = []
    monkeypatch.setattr(llm, "_default_transport", lambda: lambda *a, **kw: transport_calls.append(a))

    digest = "a" * 64
    with pytest.raises((ProposeInputError, VaultRootError)):
        propose_from_part({"body": "after", "part_digest": digest}, vault)

    assert list(outside.iterdir()) == []
    assert transport_calls == []
