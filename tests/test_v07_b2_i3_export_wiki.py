"""v0.7 batch 2 (I3): export-wiki copy, asset_base_url rewriting, safety, MCP, and docs."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from octopus_kb_compound.cli import main
from octopus_kb_compound.config import ConfigError, load_config
from octopus_kb_compound.resolver import VaultRootError
from tests.test_apply import _seed


FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
REPO_ROOT = Path(__file__).resolve().parents[1]


def _snapshot_tree(root: Path) -> dict[str, bytes | None]:
    snap: dict[str, bytes | None] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if p.is_symlink():
            snap[rel] = f"symlink:{p.readlink()}".encode("utf-8")
        elif p.is_file():
            snap[rel] = p.read_bytes()
        else:
            snap[rel] = None
    return snap


def test_i3_export_wiki_rewrites_markdown_and_t2_embeds_cjk_spaces_and_nested_paths(
    tmp_path: Path, capsys
):
    pytest.importorskip("markitdown")
    vault = _seed(tmp_path / "vault")
    # Ingest real two.docx to get raw/assets/sample/431ced6916a2.png
    assert main(["ingest-file", str(FIXTURES_DIR / "two.docx"), "--vault", str(vault)]) == 0
    capsys.readouterr()

    # Create additional assets with CJK + spaces + parens, and ambiguous basename dup.png
    cjk_asset = vault / "raw" / "assets" / "中文 报告" / "架构 图 (1).png"
    cjk_asset.parent.mkdir(parents=True)
    cjk_asset.write_bytes(b"fake-cjk-png")
    dup1 = vault / "raw" / "assets" / "a" / "dup.png"
    dup2 = vault / "raw" / "assets" / "b" / "dup.png"
    dup1.parent.mkdir(parents=True)
    dup2.parent.mkdir(parents=True)
    dup1.write_bytes(b"dup1")
    dup2.write_bytes(b"dup2")

    outside_img = tmp_path / "outside.png"
    outside_img.write_bytes(b"secret")
    escaped_link = vault / "raw" / "assets" / "escape.png"
    escaped_link.symlink_to(outside_img)

    # Configure export.asset_base_url WITH trailing slash (must not produce double slash)
    (vault / ".octopus-kb").mkdir(exist_ok=True)
    (vault / ".octopus-kb" / "config.toml").write_text(
        'version = 1\n\n[export]\nasset_base_url = "https://cdn.example.com/kb/"\n',
        encoding="utf-8",
    )

    nested_page = vault / "wiki" / "concepts" / "sub" / "Deep.md"
    nested_page.parent.mkdir(parents=True)
    nested_page.write_text(
        '---\ntitle: "Deep"\ntype: concept\nlang: zh\nrole: concept\nlayer: wiki\nsummary: "Deep page."\n---\n'
        "# Deep\n\n"
        "Relative DOCX image: ![Docx Fig](../../../raw/assets/sample/431ced6916a2.png)\n\n"
        "CJK+Space escaped: ![中文图](../../../raw/assets/中文%20报告/架构%20图%20%281%29.png)\n\n"
        "CJK+Space raw: ![中文图2](../../../raw/assets/中文 报告/架构 图 (1).png)\n\n"
        "Embed basename: ![[431ced6916a2.png]]\n\n"
        "Embed explicit+alias: ![[raw/assets/sample/431ced6916a2.png|Custom Alt]]\n\n"
        "Page embed untouched: ![[LOG]]\n\n"
        "Ambiguous embed: ![[dup.png]]\n\n"
        "Missing embed: ![[nonexistent.png]]\n\n"
        "Absolute URL: ![Remote](https://other.example/img.png)\n\n"
        "Placeholder: ![Broken](#image-unavailable)\n\n"
        "Outside relative: ![Escape](../../../../outside.png)\n\n"
        "Outside symlink: ![SymEscape](../../../raw/assets/escape.png)\n\n"
        "```markdown\n"
        "![CodeFence](../../../raw/assets/sample/431ced6916a2.png)\n"
        "![[431ced6916a2.png]]\n"
        "```\n\n"
        "Inline code: `![Inline](../../../raw/assets/sample/431ced6916a2.png)` and `![[431ced6916a2.png]]`.\n",
        encoding="utf-8",
    )

    before_vault = _snapshot_tree(vault)
    out_dir = tmp_path / "exported"

    rc = main(["export-wiki", "--vault", str(vault), "--out", str(out_dir)])
    cap = capsys.readouterr()
    assert rc == 0, cap.err
    assert str(out_dir) in cap.out

    # Vault is completely unchanged
    assert _snapshot_tree(vault) == before_vault

    # No marker file; mirrored vault-relative paths under <out>/wiki/
    assert not (out_dir / ".octopus-kb-export").exists()
    assert (out_dir / "wiki" / "LOG.md").is_file()
    exported_deep = out_dir / "wiki" / "concepts" / "sub" / "Deep.md"
    assert exported_deep.is_file()
    assert not (out_dir / "raw").exists()
    assert not (out_dir / "AGENTS.md").exists()

    text = exported_deep.read_text(encoding="utf-8")
    assert "https://cdn.example.com/kb//" not in text
    assert (
        "Relative DOCX image: ![Docx Fig](https://cdn.example.com/kb/raw/assets/sample/431ced6916a2.png)"
        in text
    )
    expected_cjk_url = (
        "https://cdn.example.com/kb/raw/assets/"
        "%E4%B8%AD%E6%96%87%20%E6%8A%A5%E5%91%8A/"
        "%E6%9E%B6%E6%9E%84%20%E5%9B%BE%20%281%29.png"
    )
    assert f"CJK+Space escaped: ![中文图]({expected_cjk_url})" in text
    assert f"CJK+Space raw: ![中文图2]({expected_cjk_url})" in text
    assert (
        "Embed basename: ![431ced6916a2.png](https://cdn.example.com/kb/raw/assets/sample/431ced6916a2.png)"
        in text
    )
    assert (
        "Embed explicit+alias: ![Custom Alt](https://cdn.example.com/kb/raw/assets/sample/431ced6916a2.png)"
        in text
    )
    assert "Page embed untouched: ![[LOG]]" in text

    # Unchanged links with warnings
    assert "Ambiguous embed: ![[dup.png]]" in text
    assert "Missing embed: ![[nonexistent.png]]" in text
    assert "Absolute URL: ![Remote](https://other.example/img.png)" in text
    assert "Placeholder: ![Broken](#image-unavailable)" in text
    assert "Outside relative: ![Escape](../../../../outside.png)" in text
    assert "Outside symlink: ![SymEscape](../../../raw/assets/escape.png)" in text
    assert "dup.png" in cap.err
    assert "nonexistent.png" in cap.err
    assert "https://other.example/img.png" in cap.err
    assert "#image-unavailable" in cap.err
    assert "outside.png" in cap.err
    assert "escape.png" in cap.err

    # Code blocks and inline code untouched
    assert "![CodeFence](../../../raw/assets/sample/431ced6916a2.png)" in text
    assert "`![Inline](../../../raw/assets/sample/431ced6916a2.png)`" in text
    assert "`![[431ced6916a2.png]]`" in text


def test_i3_export_wiki_without_asset_base_url_is_byte_identical_and_prints_notice(
    tmp_path: Path, capsys
):
    vault = _seed(tmp_path / "vault")
    page = vault / "wiki" / "CRLF.md"
    raw_bytes = (
        b"---\r\ntitle: \"CRLF\"\r\ntype: note\r\nlang: en\r\nrole: note\r\n"
        b"layer: wiki\r\nsummary: \"s\"\r\n---\r\n![Pic](../raw/assets/sample/a.png)\r\n"
    )
    page.write_bytes(raw_bytes)
    before_vault = _snapshot_tree(vault)
    out_dir = tmp_path / "out-plain"

    rc = main(["export-wiki", "--vault", str(vault), "--out", str(out_dir)])
    cap = capsys.readouterr()
    assert rc == 0, cap.err
    assert _snapshot_tree(vault) == before_vault
    assert (out_dir / "wiki" / "CRLF.md").read_bytes() == raw_bytes
    assert (out_dir / "wiki" / "LOG.md").read_bytes() == (vault / "wiki" / "LOG.md").read_bytes()
    combined = (cap.out + "\n" + cap.err).lower()
    assert "not render" in combined and "downstream" in combined


@pytest.mark.parametrize(
    "bad_url",
    [
        "ftp://cdn.example.com/assets",
        "file:///tmp/assets",
        "javascript:alert(1)",
        "/relative/path",
        "https://",
        "https://cdn.example.com/assets?token=abc",
        "https://cdn.example.com/assets?foo=bar",
        "https://cdn.example.com/assets?",
        "https://cdn.example.com/assets#section",
        "https://cdn.example.com/assets#",
        "https://user:pass@cdn.example.com/assets",
        "https://user@cdn.example.com/assets",
        "https://cdn.example.com/has space",
        "",
    ],
)
def test_i3_bad_asset_base_url_rejected(tmp_path: Path, capsys, bad_url: str):
    vault = _seed(tmp_path / "vault")
    (vault / ".octopus-kb").mkdir(exist_ok=True)
    (vault / ".octopus-kb" / "config.toml").write_text(
        f'version = 1\n\n[export]\nasset_base_url = "{bad_url}"\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_config(vault)

    out_dir = tmp_path / "out"
    rc = main(["export-wiki", "--vault", str(vault), "--out", str(out_dir)])
    assert rc == 2
    assert not out_dir.exists()


def test_i3_refuses_existing_dotdot_missing_parent_symlink_parent_and_vault_paths(
    tmp_path: Path, capsys
):
    vault = _seed(tmp_path / "vault")
    before = _snapshot_tree(vault)

    # Inside vault (root, child, nested)
    for bad_out in (vault, vault / "exported", vault / "wiki" / "exported"):
        rc = main(["export-wiki", "--vault", str(vault), "--out", str(bad_out)])
        assert rc == 2
        assert capsys.readouterr().err.strip()
    assert _snapshot_tree(vault) == before

    # Symlink pointing inside vault
    sym_out = tmp_path / "sym-into-vault"
    sym_out.symlink_to(vault)
    rc_sym = main(["export-wiki", "--vault", str(vault), "--out", str(sym_out)])
    assert rc_sym == 2
    assert _snapshot_tree(vault) == before

    # Ancestor of vault
    rc_parent = main(["export-wiki", "--vault", str(vault), "--out", str(tmp_path)])
    assert rc_parent == 2

    # Lexical '..' traversal rejected before touching disk (including non-empty target & vault intermediate)
    notes = tmp_path / "notes"
    (notes / "wiki").mkdir(parents=True)
    personal = notes / "wiki" / "Personal.md"
    personal.write_text("unrelated\n", encoding="utf-8")
    rc_dotdot = main(["export-wiki", "--vault", str(vault), "--out", str(notes / "absent" / "..")])
    assert rc_dotdot == 2
    assert personal.read_text(encoding="utf-8") == "unrelated\n"
    assert not (notes / ".octopus-kb-export").exists()

    rc_vault_inter = main(
        ["export-wiki", "--vault", str(vault), "--out", str(vault / "scratch" / ".." / ".." / "out")]
    )
    assert rc_vault_inter == 2
    assert not (vault / "scratch").exists()
    assert not (tmp_path / "out").exists()
    assert _snapshot_tree(vault) == before

    # Missing intermediate parent is never created
    rc_missing_parent = main(
        ["export-wiki", "--vault", str(vault), "--out", str(tmp_path / "no-such-parent" / "out")]
    )
    assert rc_missing_parent == 2
    assert not (tmp_path / "no-such-parent").exists()

    # Symlinked parent P itself is refused
    real_parent = tmp_path / "real-parent"
    real_parent.mkdir()
    sym_parent = tmp_path / "sym-parent"
    sym_parent.symlink_to(real_parent)
    rc_sym_parent = main(["export-wiki", "--vault", str(vault), "--out", str(sym_parent / "out")])
    assert rc_sym_parent == 2
    assert not (real_parent / "out").exists()

    # Case-alias of vault as parent P is caught by (st_dev, st_ino)
    alt_vault = tmp_path / "VAULT"
    if alt_vault.exists() and alt_vault.samefile(vault):
        rc_case = main(["export-wiki", "--vault", str(vault), "--out", str(alt_vault / "export")])
        assert rc_case == 2
        assert not (vault / "export").exists()
        assert _snapshot_tree(vault) == before

    # Any pre-existing destination (non-empty dir, empty dir, regular file, symlink) refuses with export_out_exists
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "keep.txt").write_text("important\n", encoding="utf-8")
    rc_nonempty = main(["export-wiki", "--vault", str(vault), "--out", str(foreign)])
    err_nonempty = capsys.readouterr().err
    assert rc_nonempty == 2
    assert "export_out_exists:" in err_nonempty
    assert "choose a new directory or remove the old export" in err_nonempty
    assert (foreign / "keep.txt").read_text(encoding="utf-8") == "important\n"

    empty_dir = tmp_path / "empty-existing"
    empty_dir.mkdir()
    rc_empty = main(["export-wiki", "--vault", str(vault), "--out", str(empty_dir)])
    err_empty = capsys.readouterr().err
    assert rc_empty == 2
    assert "export_out_exists:" in err_empty

    reg_file = tmp_path / "regular-file"
    reg_file.write_text("data\n", encoding="utf-8")
    rc_file = main(["export-wiki", "--vault", str(vault), "--out", str(reg_file)])
    assert rc_file == 2
    assert "export_out_exists:" in capsys.readouterr().err
    assert reg_file.read_text(encoding="utf-8") == "data\n"


def test_i3_fresh_dir_only_refuses_reexport_and_preserves_existing_tree(tmp_path: Path, capsys):
    import os

    vault = _seed(tmp_path / "vault")
    extra = vault / "wiki" / "topics" / "Temp.md"
    extra.parent.mkdir(parents=True)
    extra.write_text("# Temp\n", encoding="utf-8")
    out_dir = tmp_path / "export-out"

    assert main(["export-wiki", "--vault", str(vault), "--out", str(out_dir)]) == 0
    capsys.readouterr()
    assert not (out_dir / ".octopus-kb-export").exists()
    assert (out_dir / "wiki" / "topics" / "Temp.md").is_file()

    # Add a personal note and a hard-linked vault page into out_dir, then attempt re-export -> MUST refuse
    personal = out_dir / "wiki" / "Personal.md"
    personal.write_text("Private note\n", encoding="utf-8")
    vault_second = vault / "wiki" / "Second.md"
    vault_second.write_text("Independent text\n", encoding="utf-8")
    linked = out_dir / "wiki" / "LOG.md"
    linked.unlink()
    os.link(vault_second, linked)

    rc_again = main(["export-wiki", "--vault", str(vault), "--out", str(out_dir)])
    err_again = capsys.readouterr().err
    assert rc_again == 2
    assert "export_out_exists:" in err_again
    assert "choose a new directory or remove the old export" in err_again
    assert personal.read_text(encoding="utf-8") == "Private note\n"
    assert vault_second.read_text(encoding="utf-8") == "Independent text\n"

    # Exporting to a new directory succeeds cleanly
    extra.unlink()
    out_dir2 = tmp_path / "export-out-2"
    assert main(["export-wiki", "--vault", str(vault), "--out", str(out_dir2)]) == 0
    capsys.readouterr()
    assert not (out_dir2 / "wiki" / "topics" / "Temp.md").exists()
    assert (out_dir2 / "wiki" / "LOG.md").is_file()


def test_i3_missing_wiki_and_scan_error_refuse_symlink_warns_and_failure_retains_partial_tree(
    tmp_path: Path, capsys, monkeypatch
):
    import errno
    import os
    from unittest.mock import patch

    from octopus_kb_compound.export import export_wiki_pages
    from octopus_kb_compound.proposals import ValidateInputError, ValidateRuntimeError

    # Missing wiki root refuses without creating out_dir
    v_missing = tmp_path / "v_missing"
    v_missing.mkdir()
    out_missing = tmp_path / "out_missing"
    with pytest.raises(ValidateInputError, match="export_wiki_missing"):
        export_wiki_pages(v_missing, out_missing)
    assert not out_missing.exists()

    # Enumeration error refuses with export_scan_failed without creating out_dir
    v_err = _seed(tmp_path / "v_err")
    out_err = tmp_path / "out_err"
    real_scandir = os.scandir

    def fail_scandir(path):
        if str(path) == str(v_err.resolve() / "wiki"):
            raise OSError(errno.EIO, "simulated read error")
        return real_scandir(path)

    with patch("os.scandir", side_effect=fail_scandir):
        with pytest.raises(ValidateRuntimeError, match=r"export_scan_failed:.*simulated read error"):
            export_wiki_pages(v_err, out_err)
    assert not out_err.exists()

    # Symlinked wiki root is skipped with a warning
    v_symroot = _seed(tmp_path / "v_symroot")
    (v_symroot / "wiki").rename(v_symroot / "archive")
    (v_symroot / "wiki").symlink_to(v_symroot / "archive")
    out_symroot = tmp_path / "out_symroot"
    res_symroot = export_wiki_pages(v_symroot, out_symroot)
    assert res_symroot.pages_exported == 0
    assert res_symroot.warnings and any("symlink" in w.lower() for w in res_symroot.warnings)

    # Symlinked page inside wiki is skipped with a warning
    v_sympage = _seed(tmp_path / "v_sympage")
    ext = tmp_path / "ext.md"
    ext.write_text("# External\n", encoding="utf-8")
    (v_sympage / "wiki" / "linked.md").symlink_to(ext)
    out_sympage = tmp_path / "out_sympage"
    res_sympage = export_wiki_pages(v_sympage, out_sympage)
    assert not (out_sympage / "wiki" / "linked.md").exists()
    assert any("linked.md" in w for w in res_sympage.warnings)

    # Mid-export failure never deletes anything: partial tree is RETAINED and export_incomplete is raised
    v_fail = _seed(tmp_path / "v_fail")
    (v_fail / "wiki" / "B_second.md").write_text("# Second\n", encoding="utf-8")
    out_fail = tmp_path / "out_fail"
    from octopus_kb_compound import export as export_mod

    real_write = export_mod._write_exclusive_nofollow
    calls = 0

    def fail_second_write(dest, *args):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError(errno.ENOSPC, "simulated disk full")
        return real_write(dest, *args)

    with patch.object(export_mod, "_write_exclusive_nofollow", side_effect=fail_second_write):
        with pytest.raises(ValidateRuntimeError) as caught:
            export_wiki_pages(v_fail, out_fail)
    msg = str(caught.value)
    assert f"export_incomplete:{out_fail}" in msg
    assert f"partial export left in {out_fail}; delete it and run again" in msg
    assert "simulated disk full" in msg
    assert isinstance(caught.value.__cause__, OSError)
    # Partial tree and already-exported first file stay intact
    assert out_fail.is_dir()
    assert (out_fail / "wiki" / "B_second.md").is_file()


@pytest.mark.parametrize("kind", ["edit", "replace", "different_name", "folder_replaced"])
def test_f1_export_never_deletes_concurrent_edits_replacements_or_moved_folders(
    tmp_path: Path, capsys, kind: str
):
    import errno
    import os
    from unittest.mock import patch

    from octopus_kb_compound import export as export_mod
    from octopus_kb_compound.proposals import ValidateRuntimeError

    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / "wiki" / "A.md").write_text("A", encoding="utf-8")
    (vault / "wiki" / "B.md").write_text("B", encoding="utf-8")
    out_dir = tmp_path / "out"
    prior = out_dir / "wiki" / "A.md"
    other = out_dir / "wiki" / "private.md"

    real_write = export_mod._write_exclusive_nofollow

    def interleave(dest, *args):
        if dest.name == "B.md":
            if kind == "edit":
                prior.write_text("editor save", encoding="utf-8")
            elif kind == "replace":
                alt = tmp_path / "editor"
                alt.write_text("editor save", encoding="utf-8")
                os.replace(alt, prior)
            elif kind == "different_name":
                other.write_text("editor save", encoding="utf-8")
            elif kind == "folder_replaced":
                (out_dir / "wiki").rename(out_dir / "archived")
                (out_dir / "wiki").mkdir()
                (out_dir / "wiki" / "A.md").write_text("another folder", encoding="utf-8")
            raise OSError(errno.ENOSPC, "out of space")
        return real_write(dest, *args)

    with patch.object(export_mod, "_write_exclusive_nofollow", side_effect=interleave):
        with pytest.raises(ValidateRuntimeError) as caught:
            export_mod.export_wiki_pages(vault, out_dir)
    assert f"export_incomplete:{out_dir}" in str(caught.value)
    assert f"partial export left in {out_dir}; delete it and run again" in str(caught.value)

    if kind in ("edit", "replace"):
        assert prior.read_text(encoding="utf-8") == "editor save"
    elif kind == "different_name":
        assert prior.read_text(encoding="utf-8") == "A"
        assert other.read_text(encoding="utf-8") == "editor save"
    elif kind == "folder_replaced":
        assert (out_dir / "wiki" / "A.md").read_text(encoding="utf-8") == "another folder"
        assert (out_dir / "archived" / "A.md").read_text(encoding="utf-8") == "A"

    # CLI surfaces export_incomplete with exit 1 and no traceback
    out_cli = tmp_path / "out-cli"

    def fail_cli(dest, *args):
        if dest.name == "B.md":
            raise OSError(errno.ENOSPC, "disk full")
        return real_write(dest, *args)

    with patch.object(export_mod, "_write_exclusive_nofollow", side_effect=fail_cli):
        rc = main(["export-wiki", "--vault", str(vault), "--out", str(out_cli)])
    err = capsys.readouterr().err
    assert rc == 1
    assert f"export_incomplete:{out_cli}" in err
    assert f"partial export left in {out_cli}; delete it and run again" in err
    assert (out_cli / "wiki" / "A.md").read_text(encoding="utf-8") == "A"


def test_f2_ancestor_stat_and_resolve_errors_refuse_unverifiable_before_mkdir(tmp_path: Path):
    import errno
    import inspect
    import os
    from unittest.mock import patch

    from octopus_kb_compound import export as export_mod
    from octopus_kb_compound.proposals import ValidateInputError

    root = tmp_path.resolve()
    vault = root / "v"
    (vault / "wiki").mkdir(parents=True)
    (vault / "wiki" / "a.md").write_text("a", encoding="utf-8")

    # 1. Persistent EIO on vault ancestor inside _ancestors_dev_ino
    out_in_vault = vault / "wiki" / "out"
    orig_stat = os.stat

    def persistent_eio(p, *args, **kwargs):
        if p == vault and any(f.function == "_ancestors_dev_ino" for f in inspect.stack()):
            raise OSError(errno.EIO, "simulated metadata failure")
        return orig_stat(p, *args, **kwargs)

    with patch.object(os, "stat", side_effect=persistent_eio):
        with pytest.raises(ValidateInputError, match=r"export_out_unverifiable:"):
            export_mod.export_wiki_pages(vault, out_in_vault)
    assert not out_in_vault.exists()

    # 2. Single EIO on resolved vault ancestor through a symlinked ancestor (single_io.py pattern)
    (vault / "sub" / "parent").mkdir(parents=True)
    (root / "sub").symlink_to(vault / "sub")
    out_via_sym = root / "sub" / "parent" / "export"
    faults: list[str] = []

    def one_io(p, *args, **kwargs):
        if p == vault and not faults and sys._getframe(1).f_code.co_name == "_ancestors_dev_ino":
            faults.append(str(p))
            raise OSError(errno.EIO, "read error")
        return orig_stat(p, *args, **kwargs)

    with patch.object(os, "stat", new=one_io):
        with pytest.raises(ValidateInputError, match=r"export_out_unverifiable:"):
            export_mod.export_wiki_pages(vault, out_via_sym)
    assert len(faults) == 1
    assert not (vault / "sub" / "parent" / "export").exists()

    # 3. OSError while resolving the parent chain refuses export_out_unverifiable before mkdir
    out_bad_resolve = root / "fresh-out"
    orig_resolve = Path.resolve

    def fail_resolve(self, *args, **kwargs):
        if self == root and any(f.function == "_ancestors_dev_ino" for f in inspect.stack()):
            raise OSError(errno.EIO, "resolve failure")
        return orig_resolve(self, *args, **kwargs)

    with patch.object(Path, "resolve", fail_resolve):
        with pytest.raises(ValidateInputError, match=r"export_out_unverifiable:"):
            export_mod.export_wiki_pages(vault, out_bad_resolve)
    assert not out_bad_resolve.exists()


def test_f2_asset_walk_error_refuses_export_scan_failed_before_mkdir(tmp_path: Path, capsys):
    import errno
    import os
    from unittest.mock import patch

    from octopus_kb_compound import export as export_mod
    from octopus_kb_compound.proposals import ValidateRuntimeError

    vault = tmp_path.resolve() / "vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / "wiki" / "A.md").write_text("![[scan.png]]\n", encoding="utf-8")
    for sub in ("first", "second"):
        d = vault / "raw" / sub
        d.mkdir(parents=True)
        (d / "scan.png").write_bytes(sub.encode("ascii"))

    # Control: ambiguous scan.png is not rewritten
    ctrl = export_mod.export_wiki_pages(
        vault, tmp_path / "ctrl", asset_base_url="https://assets.example.org/kb"
    )
    assert ctrl.links_rewritten == 0

    # Fault during asset directory walk must refuse export_scan_failed, not fall back to partial inventory
    real_scandir = os.scandir
    target_dir = vault / "raw" / "second"

    def fault_scandir(path):
        if str(path) == str(target_dir):
            raise OSError(errno.EIO, "offline")
        return real_scandir(path)

    out_fail = tmp_path / "new-out"
    with patch.object(os, "scandir", side_effect=fault_scandir):
        with pytest.raises(ValidateRuntimeError, match=r"export_scan_failed:.*second"):
            export_mod.export_wiki_pages(
                vault, out_fail, asset_base_url="https://assets.example.org/kb"
            )
    assert not out_fail.exists()

    # CLI exits 1 with export_scan_failed on stderr
    (vault / ".octopus-kb").mkdir(exist_ok=True)
    (vault / ".octopus-kb" / "config.toml").write_text(
        'version = 1\n\n[export]\nasset_base_url = "https://assets.example.org/kb"\n',
        encoding="utf-8",
    )
    out_cli = tmp_path / "cli-out"
    with patch.object(os, "scandir", side_effect=fault_scandir):
        rc = main(["export-wiki", "--vault", str(vault), "--out", str(out_cli)])
    err = capsys.readouterr().err
    assert rc == 1
    assert "export_scan_failed:" in err
    assert not out_cli.exists()


def test_i3_disjoint_overlap_outermost_wins_and_escaped_markdown_destination(tmp_path: Path):
    from octopus_kb_compound.export import export_wiki_pages

    vault = _seed(tmp_path / "vault")
    (vault / "raw" / "a.png").write_bytes(b"png")
    (vault / "raw" / "chart(1).png").write_bytes(b"png2")
    (vault / "wiki" / "Overlap.md").write_text(
        "![see ![[a.png]]](../raw/a.png) next sentence\n", encoding="utf-8"
    )
    (vault / "wiki" / "Escaped.md").write_text(
        r"![chart](../raw/chart\(1\).png)" + "\n", encoding="utf-8"
    )

    out_dir = tmp_path / "out"
    res = export_wiki_pages(vault, out_dir, asset_base_url="https://assets.example.org/kb")
    overlap_text = (out_dir / "wiki" / "Overlap.md").read_text(encoding="utf-8")
    escaped_text = (out_dir / "wiki" / "Escaped.md").read_text(encoding="utf-8")

    assert overlap_text == "![see ![[a.png]]](https://assets.example.org/kb/raw/a.png) next sentence\n"
    assert escaped_text == "![chart](https://assets.example.org/kb/raw/chart%281%29.png)\n"
    assert res.links_rewritten == 2
    assert not res.warnings


def test_i3_mcp_kb_export_wiki_and_vault_containment(tmp_path: Path, monkeypatch):
    mcp_src = REPO_ROOT / "mcp"
    if str(mcp_src) not in sys.path:
        sys.path.insert(0, str(mcp_src))
    from octopus_kb_mcp import cli as mcp_cli, tools as mcp_tools

    vault = _seed(tmp_path / "allowed" / "vault")
    (vault / ".octopus-kb").mkdir(exist_ok=True)
    (vault / ".octopus-kb" / "config.toml").write_text(
        'version = 1\n\n[export]\nasset_base_url = "https://cdn.example.com"\n',
        encoding="utf-8",
    )
    asset = vault / "raw" / "assets" / "demo" / "a.png"
    asset.parent.mkdir(parents=True)
    asset.write_bytes(b"png")
    (vault / "wiki" / "Note.md").write_text("![A](../raw/assets/demo/a.png)\n", encoding="utf-8")

    out_dir = tmp_path / "mcp-out"
    res = mcp_tools.export_wiki(str(vault), str(out_dir))
    assert res["pages_exported"] >= 2
    assert res["links_rewritten"] == 1
    assert not (out_dir / ".octopus-kb-export").exists()
    assert "https://cdn.example.com/raw/assets/demo/a.png" in (
        out_dir / "wiki" / "Note.md"
    ).read_text(encoding="utf-8")

    # MCP export_wiki refuses existing out_dir with export_out_exists
    from octopus_kb_compound.proposals import ValidateInputError

    with pytest.raises(ValidateInputError, match=r"export_out_exists:"):
        mcp_tools.export_wiki(str(vault), str(out_dir))

    # MCP CLI wrapper supports export-wiki too
    out_dir2 = tmp_path / "mcp-cli-out"
    assert mcp_cli.main(["export-wiki", "--vault", str(vault), "--out", str(out_dir2)]) == 0
    assert (out_dir2 / "wiki" / "Note.md").is_file()

    # Tenant-root enforcement mirrors kb_export_graph
    outside = tmp_path / "outside"
    outside.mkdir()
    table = json.dumps({"v1": {"root": str(tmp_path / "allowed"), "allowed_access_labels": ["internal"]}})
    monkeypatch.setenv("OCTOPUS_KB_VAULTS", table)
    with pytest.raises(VaultRootError) as caught:
        mcp_tools.export_wiki(outside, tmp_path / "out-outside")
    assert caught.value.reason == "outside_root"


def test_i3_readme_images_section_documents_local_dify_and_unverified_status():
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "## Images" in readme
    images_section = readme.split("## Images", 1)[1].split("\n---", 1)[0]
    assert "raw/assets/" in images_section
    assert "asset_base_url" in images_section
    assert "export-wiki" in images_section
    assert "Dify" in images_section
    assert (
        "not yet been verified" in images_section.lower()
        or "not yet verified" in images_section.lower()
    )


def test_f5_parse_markdown_images_quoted_title_parens_and_prose_apostrophes():
    from octopus_kb_compound.links import parse_markdown_images

    cases = [
        ('![a](x.png "one) two")', "x.png", ' "one) two"'),
        ("![a](x.png 'one) two')", "x.png", " 'one) two'"),
        ('![a](x.png "one ( two")', "x.png", ' "one ( two"'),
        ("![a](x.png 'one ( two')", "x.png", " 'one ( two'"),
        (r'![a](x.png "say \"hi) there\"")', "x.png", r' "say \"hi) there\""'),
    ]
    for sample, expected_target, expected_title in cases:
        imgs = parse_markdown_images(sample)
        assert len(imgs) == 1, sample
        assert imgs[0].target == expected_target
        assert imgs[0].title_part == expected_title
        assert imgs[0].span == (0, len(sample))

    prose = """That's ok: ![a](x.png "Fig 1) overview") and it's ![b](y.png 'open ( only')"""
    imgs = parse_markdown_images(prose)
    assert [(i.target, i.title_part) for i in imgs] == [
        ("x.png", ' "Fig 1) overview"'),
        ("y.png", " 'open ( only'"),
    ]


def test_f5_export_wiki_cli_rewrites_images_with_parens_in_quoted_titles(tmp_path: Path, capsys):
    vault = _seed(tmp_path / "vault")
    asset = vault / "raw" / "assets" / "x.png"
    asset.parent.mkdir(parents=True)
    asset.write_bytes(b"png-bytes")
    (vault / ".octopus-kb").mkdir(exist_ok=True)
    (vault / ".octopus-kb" / "config.toml").write_text(
        'version = 1\n\n[export]\nasset_base_url = "https://cdn.example.com/kb"\n',
        encoding="utf-8",
    )
    page = vault / "wiki" / "Titles.md"
    page.write_text(
        "# Titles\n\n"
        '![a](../raw/assets/x.png "Fig 1) overview")\n\n'
        '![b](../raw/assets/x.png "open ( only")\n\n'
        "![c](../raw/assets/x.png 'single ) paren')\n",
        encoding="utf-8",
    )
    out_dir = tmp_path / "out"
    rc = main(["export-wiki", "--vault", str(vault), "--out", str(out_dir)])
    cap = capsys.readouterr()
    assert rc == 0, cap.err
    assert cap.err.strip() == ""
    assert "links_rewritten: 3" in cap.out

    exported = (out_dir / "wiki" / "Titles.md").read_text(encoding="utf-8")
    assert '![a](https://cdn.example.com/kb/raw/assets/x.png "Fig 1) overview")' in exported
    assert '![b](https://cdn.example.com/kb/raw/assets/x.png "open ( only")' in exported
    assert "![c](https://cdn.example.com/kb/raw/assets/x.png 'single ) paren')" in exported


def test_f5_parse_markdown_images_adversarial_quoted_inputs_linear():
    from time import perf_counter
    from octopus_kb_compound.links import parse_markdown_images

    patterns = [
        lambda n: '![](x "' * n,
        lambda n: '![](x "' * n + ")",
        lambda n: "![](x '" * n,
        lambda n: "![](x '" * n + ")",
        lambda n: "That's " + "![](" * n + ")",
    ]
    for make_input in patterns:
        t0 = perf_counter()
        parse_markdown_images(make_input(2000))
        elapsed_2000 = perf_counter() - t0
        assert elapsed_2000 < 0.05, f"n=2000 took {elapsed_2000:.4f}s (expected < 0.05s)"

        t1 = perf_counter()
        parse_markdown_images(make_input(4000))
        elapsed_4000 = perf_counter() - t1
        assert elapsed_4000 < 0.15, f"n=4000 took {elapsed_4000:.4f}s (expected < 0.15s)"


@pytest.mark.parametrize("mcp", [False, True])
@pytest.mark.parametrize("failure_kind", ["eio", "disappeared", "not_regular"])
def test_g3_enumerated_regular_page_resolution_failure_refuses_cli_and_mcp(
    tmp_path: Path, capsys, mcp: bool, failure_kind: str
):
    import errno
    import os
    from unittest.mock import patch

    from octopus_kb_compound import export as export_mod
    from octopus_kb_compound.proposals import ValidateRuntimeError

    mcp_src = REPO_ROOT / "mcp"
    if str(mcp_src) not in sys.path:
        sys.path.insert(0, str(mcp_src))
    from octopus_kb_mcp import tools as mcp_tools

    vault = tmp_path.resolve() / f"v_{mcp}_{failure_kind}"
    (vault / "wiki").mkdir(parents=True)
    (vault / "wiki" / "A.md").write_text("# A\n", encoding="utf-8")
    target = vault / "wiki" / "B.md"
    target.write_text("# B\n", encoding="utf-8")
    out_dir = tmp_path.resolve() / f"out_{mcp}_{failure_kind}"

    real_resolve = Path.resolve
    real_stat = os.stat
    triggered: list[str] = []

    def fault_resolve(self: Path, *args, **kwargs):
        if self == target and kwargs.get("strict") and not triggered:
            triggered.append(failure_kind)
            if failure_kind == "eio":
                raise OSError(errno.EIO, "metadata error")
            if failure_kind == "disappeared":
                raise FileNotFoundError(errno.ENOENT, "vanished", str(self))
        return real_resolve(self, *args, **kwargs)

    def fault_stat(p, *args, **kwargs):
        caller = sys._getframe(1).f_code
        if (
            failure_kind == "not_regular"
            and Path(p) == target
            and not triggered
            and caller.co_name == "_collect_wiki_markdown_files"
            and caller.co_filename == export_mod.__file__
        ):
            triggered.append("not_regular")
            return real_stat(vault / "wiki")
        return real_stat(p, *args, **kwargs)

    patcher = (
        patch.object(os, "stat", new=fault_stat)
        if failure_kind == "not_regular"
        else patch.object(Path, "resolve", new=fault_resolve)
    )
    with patcher:
        if mcp:
            with pytest.raises(ValidateRuntimeError, match=r"export_scan_failed:.*B\.md"):
                mcp_tools.export_wiki(vault, out_dir)
        else:
            rc = main(["export-wiki", "--vault", str(vault), "--out", str(out_dir)])
            err = capsys.readouterr().err
            assert rc != 0
            assert "export_scan_failed:" in err and "B.md" in err
            assert "Traceback" not in err

    assert triggered
    assert not out_dir.exists()

    # Control: a symlinked page whose own lstat is a symlink is still skipped with a warning
    if not mcp and failure_kind == "eio":
        v_sym = tmp_path.resolve() / "v_sym_ctrl"
        (v_sym / "wiki").mkdir(parents=True)
        (v_sym / "wiki" / "A.md").write_text("# A\n", encoding="utf-8")
        (v_sym / "wiki" / "link.md").symlink_to(tmp_path / "absent.md")
        out_sym = tmp_path.resolve() / "out_sym_ctrl"
        res_sym = export_mod.export_wiki_pages(v_sym, out_sym)
        assert res_sym.pages_exported == 1
        assert (out_sym / "wiki" / "A.md").is_file()
        assert not (out_sym / "wiki" / "link.md").exists()
        assert any("link.md" in w and "symlink" in w for w in res_sym.warnings)
