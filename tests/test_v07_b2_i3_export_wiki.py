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


def test_i3_missing_wiki_and_scan_error_refuse_symlink_warns_and_failure_cleans_new_tree(
    tmp_path: Path, capsys, monkeypatch
):
    import errno
    import os
    from unittest.mock import patch

    from octopus_kb_compound.export import export_wiki_pages
    from octopus_kb_compound.proposals import ValidateInputError

    # Missing wiki root refuses without creating out_dir
    v_missing = tmp_path / "v_missing"
    v_missing.mkdir()
    out_missing = tmp_path / "out_missing"
    with pytest.raises(ValidateInputError, match="export_wiki_missing"):
        export_wiki_pages(v_missing, out_missing)
    assert not out_missing.exists()

    # Enumeration error refuses without creating out_dir
    v_err = _seed(tmp_path / "v_err")
    out_err = tmp_path / "out_err"
    real_scandir = os.scandir

    def fail_scandir(path):
        if str(path) == str(v_err.resolve() / "wiki"):
            raise OSError(errno.EIO, "simulated read error")
        return real_scandir(path)

    with patch("os.scandir", side_effect=fail_scandir):
        with pytest.raises(OSError, match="simulated read error"):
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

    # Mid-export failure removes only the files and dirs this run created
    v_fail = _seed(tmp_path / "v_fail")
    (v_fail / "wiki" / "B_second.md").write_text("# Second\n", encoding="utf-8")
    out_fail = tmp_path / "out_fail"
    from octopus_kb_compound import export as export_mod

    real_write = export_mod._write_exclusive_nofollow
    calls = 0

    def fail_second_write(dest, data, created_files):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError(errno.ENOSPC, "simulated disk full")
        return real_write(dest, data, created_files)

    with patch.object(export_mod, "_write_exclusive_nofollow", side_effect=fail_second_write):
        with pytest.raises(OSError, match="simulated disk full"):
            export_wiki_pages(v_fail, out_fail)
    assert not out_fail.exists()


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
