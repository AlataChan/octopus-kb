"""RED-first regression tests for v0.7 batch 3 fix round 2: R5, R6 & small propose items."""

from __future__ import annotations

import inspect
import json
from pathlib import Path

import pytest

from octopus_kb_compound import active, lint, propose as p
from octopus_kb_compound.proposals import ProposalCollisionError
from tests.test_phase2a_lineage import _activate_partial, _seed_wiki, world  # noqa: F401
from tests.test_v07_b3_s1_t1_proposals import (
    _allow_default_endpoint,
    _install_transport,
    _ops_only_append,
    _vault,
    _wrap_chat,
)
from tests.test_v07_b3_s2_t4_identity_provenance import _activate_doc, _setup_vault


# --- R5: Staging evidence in propose.py ---


def test_r5_broken_staging_root_refused_before_part_write_or_send(
    world, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    v, k, _ = world
    _seed_wiki(v)
    built, _, _ = _activate_partial(v, k)
    part = built["parts"][0]
    _allow_default_endpoint(monkeypatch)
    calls = _install_transport(monkeypatch, [_wrap_chat(_ops_only_append())])

    stage = v / ".octopus-kb" / "staging"
    stage.rename(stage.with_suffix(".bak"))
    stage.write_text("not a dir", encoding="utf-8")

    # 1. propose_from_part refuses before writing part file or calling model.
    with pytest.raises(p.ProposeRuntimeError, match="staging_unreadable"):
        p.propose_from_part(part, v)
    assert calls == []
    assert not (v / ".octopus-kb" / "part-propose" / f"{part['part_digest']}.md").exists()
    assert list((v / ".octopus-kb" / "proposals").glob("*.json")) == []

    # 2. Direct part file via propose_from_raw also refuses before calling model.
    part_dir = v / ".octopus-kb" / "part-propose"
    part_dir.mkdir(parents=True, exist_ok=True)
    direct_part = part_dir / f"{part['part_digest']}.md"
    direct_part.write_text(str(part.get("body") or "Body\n"), encoding="utf-8")
    with pytest.raises(p.ProposeRuntimeError, match="staging_unreadable"):
        p.propose_from_raw(direct_part, v)
    assert calls == []
    assert list((v / ".octopus-kb" / "proposals").glob("*.json")) == []


def test_r5_malformed_staged_record_without_trusted_binding_refused_before_write_or_send(
    world, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    v, k, _ = world
    _seed_wiki(v)
    built, _, _ = _activate_partial(v, k)
    part = built["parts"][0]
    _allow_default_endpoint(monkeypatch)
    calls = _install_transport(monkeypatch, [_wrap_chat(_ops_only_append())])

    stage = v / ".octopus-kb" / "staging"
    staged_file = next(stage.glob(f"*/*/{part['part_digest']}.json"))
    staged_file.write_bytes(b"{")

    # 1. propose_from_part refuses before writing part file or sending.
    with pytest.raises(p.ProposeRuntimeError, match="staging_unreadable"):
        p.propose_from_part(part, v)
    assert calls == []
    assert not (v / ".octopus-kb" / "part-propose" / f"{part['part_digest']}.md").exists()
    assert list((v / ".octopus-kb" / "proposals").glob("*.json")) == []

    # 2. Direct part file refuses before sending.
    part_dir = v / ".octopus-kb" / "part-propose"
    part_dir.mkdir(parents=True, exist_ok=True)
    direct_part = part_dir / f"{part['part_digest']}.md"
    direct_part.write_text(str(part.get("body") or "Body\n"), encoding="utf-8")
    with pytest.raises(p.ProposeRuntimeError, match="staging_unreadable"):
        p.propose_from_raw(direct_part, v)
    assert calls == []
    assert list((v / ".octopus-kb" / "proposals").glob("*.json")) == []


def test_r5_ordinary_raw_and_clean_no_match_keep_working(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    v, raw = _vault(tmp_path)
    _allow_default_endpoint(monkeypatch)
    calls = _install_transport(
        monkeypatch,
        [_wrap_chat(_ops_only_append()), _wrap_chat(_ops_only_append())],
    )

    # Ordinary raw file works even if .octopus-kb/staging is a regular file.
    stage = v / ".octopus-kb" / "staging"
    stage.parent.mkdir(parents=True, exist_ok=True)
    stage.write_text("broken", encoding="utf-8")
    res_raw = p.propose_from_raw(raw, v)
    assert res_raw.proposal_id and len(calls) == 1

    # Clean "no match" (valid empty staging dir) still allows an unbound part.
    stage.unlink()
    stage.mkdir()
    digest = "a" * 64
    res_part = p.propose_from_part({"part_digest": digest, "body": "Unbound body.\n"}, v)
    assert res_part.proposal_id and len(calls) == 2


# --- Small propose.py items: saved proposal duplicate keys + dead code cleanup ---


def test_small_saved_proposal_duplicate_json_keys_is_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    v, raw = _vault(tmp_path)
    _allow_default_endpoint(monkeypatch)
    calls = _install_transport(monkeypatch, [_wrap_chat(_ops_only_append())])

    first = p.propose_from_raw(raw, v)
    saved = v / first.path
    raw_json = saved.read_text(encoding="utf-8")
    saved.write_text('{"status":"changed",' + raw_json[1:], encoding="utf-8")

    with pytest.raises(ProposalCollisionError):
        p.propose_from_raw(raw, v)
    assert len(calls) == 1


def test_small_unused_lineage_helper_and_param_removed() -> None:
    assert not hasattr(p, "_lineage_is_required")
    params = list(inspect.signature(p._source_requires_lineage).parameters)
    assert params == ["root", "canonical"]


# --- R6: Coherent bindings validation in ckr/lint.py ---


@pytest.mark.parametrize("bad_logical", [[], {"id": "doc"}, 123, True, None])
def test_r6_malformed_logical_id_never_raises_and_keeps_findings_visible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_logical: object
) -> None:
    v, k = _setup_vault(tmp_path, monkeypatch)
    for letter in "ab":
        _, _, paths = _activate_doc(
            v, k, placement=f"docs/{letter}.docx", part_specs=[("part-0", "body")]
        )
        bfile = (v / paths[0]).with_name("bindings.json")
        data = json.loads(bfile.read_bytes())
        data["logical_document_id"] = bad_logical
        bfile.write_text(json.dumps(data), encoding="utf-8")

    view = active.load_view(v)
    findings = lint.lint_pages(view.pages, vault_root=v, provenance_by_path=view.provenance)
    assert any(row.code == "DUPLICATE_CANONICAL_PAGE" for row in findings)


def test_r6_page_only_or_incoherent_part_rows_do_not_suppress_duplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    v, k = _setup_vault(tmp_path, monkeypatch)
    for letter in "ab":
        _, _, paths = _activate_doc(
            v, k, placement=f"docs/{letter}.docx", part_specs=[("part-0", "body")]
        )
        rev_dir = (v / paths[0]).parent
        extra = rev_dir / "extra.md"
        extra_rel = extra.relative_to(v).as_posix()
        extra.write_text(
            "---\ntitle: Shared Notes\ntype: note\nrole: note\nlayer: wiki\nlang: en\nsummary: Notes\n---\nContent\n",
            encoding="utf-8",
        )
        # Also test a bool index, empty part_id, and mismatched index/page name.
        bool_page = rev_dir / "0001.md"
        bool_rel = bool_page.relative_to(v).as_posix()
        bool_page.write_text(
            "---\ntitle: Bool Title\ntype: note\nrole: note\nlayer: wiki\nlang: en\nsummary: Notes\n---\nContent\n",
            encoding="utf-8",
        )
        empty_id_page = rev_dir / "0002.md"
        empty_id_rel = empty_id_page.relative_to(v).as_posix()
        empty_id_page.write_text(
            "---\ntitle: Empty Id Title\ntype: note\nrole: note\nlayer: wiki\nlang: en\nsummary: Notes\n---\nContent\n",
            encoding="utf-8",
        )
        mismatch_page = rev_dir / "0004.md"
        mismatch_rel = mismatch_page.relative_to(v).as_posix()
        mismatch_page.write_text(
            "---\ntitle: Mismatch Title\ntype: note\nrole: note\nlayer: wiki\nlang: en\nsummary: Notes\n---\nContent\n",
            encoding="utf-8",
        )

        bfile = rev_dir / "bindings.json"
        data = json.loads(bfile.read_bytes())
        data["parts"].extend(
            [
                {"page": extra_rel},
                {"index": True, "part_id": "part-bool", "page": bool_rel},
                {"index": 2, "part_id": "", "page": empty_id_rel},
                {"index": 3, "part_id": "part-3", "page": mismatch_rel},
            ]
        )
        bfile.write_text(json.dumps(data), encoding="utf-8")

    view = active.load_view(v)
    findings = lint.lint_pages(view.pages, vault_root=v, provenance_by_path=view.provenance)
    dup_paths = {row.path for row in findings if row.code == "DUPLICATE_CANONICAL_PAGE"}
    assert any("extra.md" in path for path in dup_paths)
    assert any("0001.md" in path for path in dup_paths)
    assert any("0002.md" in path for path in dup_paths)
    assert any("0004.md" in path for path in dup_paths)
    # Genuine part 0000.md across the two revisions is still suppressed.
    assert not any("0000.md" in path for path in dup_paths)


@pytest.mark.parametrize("dup_kind", ["index", "page"])
def test_r6_duplicate_index_or_page_invalidates_entire_bindings_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dup_kind: str
) -> None:
    v, k = _setup_vault(tmp_path, monkeypatch)
    for letter in "ab":
        _, _, paths = _activate_doc(
            v, k, placement=f"docs/{letter}.docx", part_specs=[("part-0", "body")]
        )
        rev_dir = (v / paths[0]).parent
        bfile = rev_dir / "bindings.json"
        data = json.loads(bfile.read_bytes())
        if dup_kind == "index":
            data["parts"].append(
                {
                    "index": 0,
                    "part_id": "part-dup",
                    "page": f".octopus-kb/revisions/{rev_dir.name}/0099.md",
                }
            )
        else:
            data["parts"].append(
                {
                    "index": 1,
                    "part_id": "part-dup",
                    "page": paths[0],
                }
            )
        bfile.write_text(json.dumps(data), encoding="utf-8")

    view = active.load_view(v)
    findings = lint.lint_pages(view.pages, vault_root=v, provenance_by_path=view.provenance)
    # Because the whole bindings record is malformed, even 0000.md stays visible.
    assert any(row.code == "DUPLICATE_CANONICAL_PAGE" and "0000.md" in row.path for row in findings)
