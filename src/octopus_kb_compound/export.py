from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
import shutil
import stat
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from octopus_kb_compound.adapters.obsidian.store import ObsidianStore
from octopus_kb_compound.config import validate_asset_base_url
from octopus_kb_compound.links import (
    build_alias_index,
    build_page_link_index,
    frontmatter_aliases,
    is_asset_embed,
    normalize_page_name,
    parse_markdown_images,
    parse_wikilinks,
)
from octopus_kb_compound.models import PageRecord
from octopus_kb_compound.proposals import ValidateInputError
from octopus_kb_compound.resolver import VaultRootError, contained_leaf


ARTIFACT_NAMES = ("nodes.json", "edges.json", "manifest.json", "aliases.json")
EXPORT_MARKER_NAME = ".octopus-kb-export"
_IGNORED_ASSET_DIRS = frozenset({".octopus-kb", ".git", ".venv", "__pycache__"})
_IMAGE_EMBED_EXTS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".bmp",
        ".tif",
        ".tiff",
        ".svg",
        ".emf",
        ".wmf",
        ".ico",
        ".avif",
        ".bin",
    }
)


@dataclass(slots=True)
class ExportWikiResult:
    out_dir: Path
    pages_exported: int
    links_rewritten: int
    asset_base_url: str | None = None
    warnings: list[str] = field(default_factory=list)
    note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "out_dir": str(self.out_dir),
            "pages_exported": self.pages_exported,
            "links_rewritten": self.links_rewritten,
            "asset_base_url": self.asset_base_url,
            "warnings": list(self.warnings),
            "note": self.note,
        }


def export_graph_artifacts(vault: str | Path, out_dir: str | Path) -> None:
    root = Path(vault)
    output = Path(out_dir)
    output.mkdir(parents=True, exist_ok=True)

    store = ObsidianStore(root)
    pages = store.list_page_records()
    alias_index = build_alias_index(pages)
    nodes = _nodes(pages)
    node_ids = {node["id"] for node in nodes}
    edges = _edges(pages, alias_index, node_ids)
    manifest = {
        "pages": [page.path for page in pages],
        "provenance": {page.path: store.provenance_for(page.path) for page in pages},
    }

    with tempfile.TemporaryDirectory(prefix="octopus-export-", dir=str(output.parent)) as workspace:
        staging = Path(workspace) / "staging"
        staging.mkdir()
        _write_json(staging / "nodes.json", nodes)
        _write_json(staging / "edges.json", edges)
        _write_json(staging / "manifest.json", manifest)
        _write_json(staging / "aliases.json", alias_index)

        backup_dir = Path(workspace) / "backup"
        backup_dir.mkdir()
        pre_existing: dict[str, bool] = {}
        for name in ARTIFACT_NAMES:
            target = output / name
            pre_existing[name] = target.exists()
            if target.exists():
                shutil.copy2(target, backup_dir / name)

        committed: list[str] = []
        try:
            for name in ARTIFACT_NAMES:
                _commit_artifact(staging / name, output / name)
                committed.append(name)
        except OSError:
            for name in committed:
                backup = backup_dir / name
                target = output / name
                if pre_existing.get(name) and backup.exists():
                    shutil.copy2(backup, target)
                else:
                    try:
                        target.unlink()
                    except FileNotFoundError:
                        pass
            raise


def _commit_artifact(src: Path, dst: Path) -> None:
    os.replace(src, dst)


def _nodes(pages: list[PageRecord]) -> list[dict]:
    page_nodes: list[dict] = []
    alias_nodes: dict[str, dict] = {}
    for page in pages:
        aliases = frontmatter_aliases(page)
        page_nodes.append(
            {
                "id": _page_id(page),
                "title": page.title,
                "type": str(page.frontmatter.get("type") or page.frontmatter.get("role") or "page"),
                "role": page.frontmatter.get("role"),
                "layer": page.frontmatter.get("layer"),
                "aliases": aliases,
            }
        )
        for alias in aliases:
            node = {
                "id": _alias_id(alias),
                "title": alias,
                "type": "alias",
                "role": None,
                "layer": None,
                "aliases": [],
            }
            alias_nodes.setdefault(node["id"], node)
    return page_nodes + list(alias_nodes.values())


def _edges(pages: list[PageRecord], alias_index: dict[str, str], node_ids: set[str]) -> list[dict]:
    del alias_index
    page_index = build_page_link_index(pages)
    edges: list[dict] = []
    for page in pages:
        source = _page_id(page)
        for link in parse_wikilinks(page.body):
            if not link.target or is_asset_embed(link):
                continue
            target = page_index.resolve_link(link, source_page=page)
            if target is None:
                continue
            edges.append({"source": source, "target": _page_id(target), "relation_type": "wikilink"})

        related = page.frontmatter.get("related_entities") or []
        if isinstance(related, list):
            for entity in related:
                if not isinstance(entity, str):
                    continue
                target = page_index.resolve_target(entity)
                if target is None or target.path == page.path:
                    continue
                edges.append({"source": source, "target": _page_id(target), "relation_type": "wikilink"})

        for alias in frontmatter_aliases(page):
            alias_node = _alias_id(alias)
            if alias_node in node_ids:
                edges.append({"source": alias_node, "target": source, "relation_type": "alias"})
    return _dedupe_edges(edges)


def _page_id(page: PageRecord) -> str:
    return f"page:{page.path}"


def _alias_id(alias: str) -> str:
    return f"alias:{normalize_page_name(alias)}"


def _dedupe_edges(edges: list[dict]) -> list[dict]:
    result: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    for edge in edges:
        key = (edge["source"], edge["target"], edge["relation_type"])
        if key in seen:
            continue
        seen.add(key)
        result.append(edge)
    return result


def _write_json(path: Path, data: object) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def export_wiki_pages(
    vault: str | Path,
    out_dir: str | Path,
    *,
    asset_base_url: str | None = None,
) -> ExportWikiResult:
    """Export a copy of ``wiki/**.md`` to ``out_dir`` without modifying the vault.

    Mirrors vault-relative paths (e.g. ``wiki/concepts/A.md`` -> ``<out>/wiki/concepts/A.md``)
    and places a ``.octopus-kb-export`` marker file at ``<out>/.octopus-kb-export``.
    """
    vault_real = Path(vault).resolve()
    if not vault_real.is_dir():
        raise ValidateInputError(f"Vault does not exist or is not a directory: {vault}")

    normalized_base: str | None = None
    if asset_base_url is not None:
        normalized_base = validate_asset_base_url(asset_base_url)

    out_path = _validate_export_out_dir(vault_real, Path(out_dir))
    wiki_files = _collect_wiki_markdown_files(vault_real)

    asset_rel_paths: set[str] = set()
    asset_by_basename: dict[str, list[str]] = {}
    if normalized_base is not None:
        asset_rel_paths, asset_by_basename = _index_vault_assets_map(vault_real)

    warnings: list[str] = []
    links_rewritten = 0
    exported_rel_set: set[str] = set()

    out_path.mkdir(parents=True, exist_ok=True)
    marker_path = out_path / EXPORT_MARKER_NAME
    if marker_path.is_symlink():
        raise ValidateInputError(f"export_out_unsafe:{out_dir}:marker_symlink")
    marker_path.write_text("octopus-kb export-wiki v1\n", encoding="utf-8")

    for rel_posix, src_file in wiki_files:
        exported_rel_set.add(rel_posix)
        dest_file = _safe_export_dest_path(out_path, rel_posix)
        dest_file.parent.mkdir(parents=True, exist_ok=True)
        raw_bytes = src_file.read_bytes()
        if normalized_base is None:
            dest_file.write_bytes(raw_bytes)
        else:
            raw_text = raw_bytes.decode("utf-8")
            rewritten, count, page_warnings = _rewrite_wiki_page_images(
                raw_text,
                page_rel=rel_posix,
                vault_real=vault_real,
                base_url=normalized_base,
                asset_rel_paths=asset_rel_paths,
                asset_by_basename=asset_by_basename,
            )
            links_rewritten += count
            warnings.extend(page_warnings)
            dest_file.write_bytes(rewritten.encode("utf-8"))

    _prune_stale_exported_wiki(out_path, exported_rel_set)

    note: str | None = None
    if normalized_base is None:
        note = (
            "export.asset_base_url is not set; relative image links were copied byte-identically "
            "and images will not render in downstream tools (such as Dify)."
        )

    return ExportWikiResult(
        out_dir=out_path,
        pages_exported=len(wiki_files),
        links_rewritten=links_rewritten,
        asset_base_url=normalized_base,
        warnings=warnings,
        note=note,
    )


def _validate_export_out_dir(vault_real: Path, out_path: Path) -> Path:
    try:
        st = os.lstat(out_path)
    except FileNotFoundError:
        st = None
    except OSError as exc:
        raise ValidateInputError(f"export_out_unsafe:{out_path}: {exc}") from exc

    if st is not None:
        if stat.S_ISLNK(st.st_mode):
            raise ValidateInputError(f"export_out_unsafe:{out_path}:symlink")
        if not stat.S_ISDIR(st.st_mode):
            raise ValidateInputError(f"export_out_not_directory:{out_path}")

    # Refuse any symlink component on existing ancestors that leads inside the vault
    out_resolved = out_path.resolve()
    if out_resolved == vault_real or out_resolved.is_relative_to(vault_real):
        raise ValidateInputError(f"export_out_inside_vault:{out_path}")
    if vault_real.is_relative_to(out_resolved):
        raise ValidateInputError(f"export_out_contains_vault:{out_path}")

    if st is not None:
        entries = list(out_path.iterdir())
        if entries:
            marker = out_path / EXPORT_MARKER_NAME
            try:
                mst = os.lstat(marker)
            except FileNotFoundError:
                raise ValidateInputError(
                    f"export_out_not_empty:{out_path} (missing {EXPORT_MARKER_NAME} marker)"
                ) from None
            if stat.S_ISLNK(mst.st_mode) or not stat.S_ISREG(mst.st_mode):
                raise ValidateInputError(f"export_out_unsafe:{out_path}:invalid_marker")
            _assert_no_symlinks_under(out_path)

    return out_path


def _assert_no_symlinks_under(root: Path) -> None:
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        cur = Path(dirpath)
        for name in dirnames:
            candidate = cur / name
            if candidate.is_symlink():
                raise ValidateInputError(f"export_out_unsafe:{candidate}:symlink")
        for name in filenames:
            candidate = cur / name
            if candidate.is_symlink():
                raise ValidateInputError(f"export_out_unsafe:{candidate}:symlink")


def _safe_export_dest_path(out_root: Path, rel_posix: str) -> Path:
    parts = PurePosixPath(rel_posix).parts
    cur = out_root
    for part in parts[:-1]:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise ValidateInputError(f"export_out_unsafe:{cur}")
    leaf = cur / parts[-1]
    try:
        lst = os.lstat(leaf)
    except FileNotFoundError:
        return leaf
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        raise ValidateInputError(f"export_out_unsafe:{leaf}")
    return leaf


def _prune_stale_exported_wiki(out_root: Path, exported_rel_set: set[str]) -> None:
    wiki_out = out_root / "wiki"
    try:
        st = os.lstat(wiki_out)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return
    for dirpath, dirnames, filenames in os.walk(wiki_out, topdown=False, followlinks=False):
        cur = Path(dirpath)
        for name in filenames:
            candidate = cur / name
            if candidate.is_symlink() or not candidate.is_file():
                continue
            rel = candidate.relative_to(out_root).as_posix()
            if rel.endswith(".md") and rel not in exported_rel_set:
                candidate.unlink()
        if cur != wiki_out:
            try:
                cur.rmdir()
            except OSError:
                pass


def _collect_wiki_markdown_files(vault_real: Path) -> list[tuple[str, Path]]:
    wiki_root = vault_real / "wiki"
    try:
        st = os.lstat(wiki_root)
    except FileNotFoundError:
        return []
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return []

    collected: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(wiki_root, followlinks=False):
        cur = Path(dirpath)
        dirnames[:] = sorted(
            d for d in dirnames if not d.startswith(".") and not (cur / d).is_symlink()
        )
        for name in sorted(filenames):
            if name.startswith(".") or not name.endswith(".md"):
                continue
            candidate = cur / name
            if candidate.is_symlink():
                continue
            try:
                resolved = contained_leaf(vault_real, candidate)
            except VaultRootError:
                continue
            if not resolved.is_file():
                continue
            rel = candidate.relative_to(vault_real).as_posix()
            collected.append((rel, resolved))
    return sorted(collected, key=lambda item: item[0])


def _index_vault_assets_map(vault_real: Path) -> tuple[set[str], dict[str, list[str]]]:
    rel_paths: set[str] = set()
    by_basename: dict[str, list[str]] = {}
    for dirpath, dirnames, filenames in os.walk(vault_real, followlinks=False):
        cur = Path(dirpath)
        dirnames[:] = [
            d
            for d in dirnames
            if d not in _IGNORED_ASSET_DIRS and not (cur / d).is_symlink()
        ]
        for filename in filenames:
            candidate = cur / filename
            try:
                resolved = candidate.resolve(strict=True)
                if not resolved.is_file() or not resolved.is_relative_to(vault_real):
                    continue
            except OSError:
                continue
            rel = candidate.relative_to(vault_real).as_posix()
            rel_paths.add(rel)
            by_basename.setdefault(filename, []).append(rel)
    return rel_paths, by_basename


def _resolve_t2_asset_embed(
    raw_target: str,
    rel_paths: set[str],
    by_basename: dict[str, list[str]],
) -> tuple[str | None, str]:
    """Resolve an Obsidian embed target via T2 rules; returns ``(vault_rel | None, status)``."""
    cleaned = raw_target.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    if not cleaned:
        return None, "missing"
    parts = PurePosixPath(cleaned).parts
    if ".." in parts:
        return None, "outside"
    if cleaned in rel_paths:
        return cleaned, "ok"
    if "/" not in cleaned:
        matches = by_basename.get(cleaned, [])
        if len(matches) == 1:
            return matches[0], "ok"
        if len(matches) > 1:
            return None, "ambiguous"
    return None, "missing"


def _encode_asset_url(base_url: str, vault_rel_posix: str) -> str:
    encoded = "/".join(
        quote(segment, safe="-._~")
        for segment in PurePosixPath(vault_rel_posix).parts
        if segment not in ("", ".")
    )
    return f"{base_url.rstrip('/')}/{encoded}"


def _split_frontmatter_prefix(raw_text: str) -> tuple[str, str]:
    """Return ``(frontmatter_prefix, body)`` preserving exact bytes/line endings."""
    start = 1 if raw_text.startswith("\ufeff") else 0
    if raw_text[start : start + 4] == "---\n":
        pos = start + 4
    elif raw_text[start : start + 5] == "---\r\n":
        pos = start + 5
    else:
        return "", raw_text

    length = len(raw_text)
    while pos < length:
        nl = raw_text.find("\n", pos)
        line_end = length if nl == -1 else nl
        line = raw_text[pos:line_end].rstrip("\r")
        next_pos = length if nl == -1 else nl + 1
        if line == "---":
            return raw_text[:next_pos], raw_text[next_pos:]
        pos = next_pos
    return "", raw_text


def _resolve_relative_image_link(
    dest: str,
    *,
    page_rel: str,
    vault_real: Path,
) -> tuple[str | None, str]:
    """Resolve a Markdown relative image link against ``vault_real``."""
    if not dest or dest.startswith("#"):
        return None, "unresolved"
    parsed = urlsplit(dest)
    if parsed.scheme or dest.startswith("//"):
        return None, "absolute"
    if dest.startswith("/") or (len(dest) >= 2 and dest[1] == ":" and dest[0].isalpha()):
        return None, "outside"

    page_dir = (vault_real / page_rel).parent
    unquoted = unquote(dest)
    candidates = [unquoted]
    if dest != unquoted:
        candidates.append(dest)

    last_reason = "unresolved"
    for cand_str in candidates:
        candidate = page_dir / cand_str
        try:
            resolved = contained_leaf(vault_real, candidate)
        except VaultRootError as exc:
            last_reason = "unresolved" if exc.reason == "not_found" else "outside"
            continue
        if not resolved.is_file():
            last_reason = "unresolved"
            continue
        vault_rel = resolved.relative_to(vault_real).as_posix()
        if any(part in _IGNORED_ASSET_DIRS for part in PurePosixPath(vault_rel).parts):
            last_reason = "outside"
            continue
        return vault_rel, "ok"
    return None, last_reason


def _rewrite_wiki_page_images(
    raw_text: str,
    *,
    page_rel: str,
    vault_real: Path,
    base_url: str,
    asset_rel_paths: set[str],
    asset_by_basename: dict[str, list[str]],
) -> tuple[str, int, list[str]]:
    prefix, body = _split_frontmatter_prefix(raw_text)
    warnings: list[str] = []
    replacements: list[tuple[int, int, str]] = []

    for img in parse_markdown_images(body):
        dest = img.target.strip()
        vault_rel, status = _resolve_relative_image_link(
            dest,
            page_rel=page_rel,
            vault_real=vault_real,
        )
        if status == "ok" and vault_rel is not None:
            url = _encode_asset_url(base_url, vault_rel)
            replacements.append(
                (img.span[0], img.span[1], f"![{img.alt}]({url}{img.title_part})")
            )
        elif status == "absolute":
            warnings.append(f"warning: {page_rel}: left absolute image link unchanged: {dest}")
        elif status == "outside":
            warnings.append(f"warning: {page_rel}: image link points outside vault: {dest}")
        else:
            warnings.append(f"warning: {page_rel}: unresolved image link: {dest}")

    for link in parse_wikilinks(body):
        if not is_asset_embed(link):
            continue
        suffix = PurePosixPath(link.target.replace("\\", "/")).suffix.casefold()
        if suffix not in _IMAGE_EMBED_EXTS:
            continue
        vault_rel, status = _resolve_t2_asset_embed(
            link.target, asset_rel_paths, asset_by_basename
        )
        if status == "ok" and vault_rel is not None:
            url = _encode_asset_url(base_url, vault_rel)
            alt = link.alias if link.alias is not None else PurePosixPath(vault_rel).name
            replacements.append((link.span[0], link.span[1], f"![{alt}]({url})"))
        elif status == "ambiguous":
            warnings.append(
                f"warning: {page_rel}: unresolved image embed (ambiguous basename): ![[{link.target}]]"
            )
        elif status == "outside":
            warnings.append(
                f"warning: {page_rel}: image embed points outside vault: ![[{link.target}]]"
            )
        else:
            warnings.append(f"warning: {page_rel}: unresolved image embed: ![[{link.target}]]")

    if not replacements:
        return raw_text, 0, warnings

    replacements.sort(key=lambda item: item[0])
    rewritten_body = body
    for start, end, repl in reversed(replacements):
        rewritten_body = rewritten_body[:start] + repl + rewritten_body[end:]
    return prefix + rewritten_body, len(replacements), warnings
