from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
import errno
import json
import os
import shutil
import stat
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any
import unicodedata
from urllib.parse import quote, unquote, urlsplit

from octopus_kb_compound.adapters.obsidian.store import ObsidianStore
from octopus_kb_compound.config import validate_asset_base_url, validate_export_materialize
from octopus_kb_compound.domain_index import (
    DomainIndex,
    DomainPageEntry,
    DomainSchemaError,
    TypedEdge,
    _is_utf8_encodable,
    build_domain_index,
    domain_manifest_entry,
    load_domain_schema,
    project_domain_nodes,
    typed_edges_for_export,
)
from octopus_kb_compound.frontmatter import FrontmatterError, parse_document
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
from octopus_kb_compound.proposals import ValidateInputError, ValidateRuntimeError
from octopus_kb_compound.resolver import VaultRootError, contained_leaf


ARTIFACT_NAMES = ("nodes.json", "edges.json", "manifest.json", "aliases.json")
_IGNORED_ASSET_DIRS = frozenset({".octopus-kb", ".git", ".venv", "__pycache__"})
_MD_ESCAPABLE_PUNCT = frozenset("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")
_MATERIALIZE_ESCAPE_CHARS = frozenset(r"\[]()!<>`*_#")
_SPLITLINES_ENDINGS = (
    "\n",
    "\r",
    "\x0b",
    "\x0c",
    "\x1c",
    "\x1d",
    "\x1e",
    "\x85",
    "\u2028",
    "\u2029",
)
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
    domain_schema = load_domain_schema(root)
    output.mkdir(parents=True, exist_ok=True)

    store = ObsidianStore(root)
    pages = store.list_page_records()
    alias_index = build_alias_index(pages)
    nodes = _nodes(pages)
    node_ids = {node["id"] for node in nodes}
    edges = _edges(pages, alias_index, node_ids)
    manifest: dict[str, Any] = {
        "pages": [page.path for page in pages],
        "provenance": {page.path: store.provenance_for(page.path) for page in pages},
    }
    if domain_schema is not None:
        domain_index = build_domain_index(pages, domain_schema)
        nodes = project_domain_nodes(nodes, domain_index)
        edges = edges + typed_edges_for_export(domain_index)
        manifest["domain_schema"] = domain_manifest_entry(domain_schema)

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
    materialize: str = "none",
) -> ExportWikiResult:
    """Export a copy of ``wiki/**.md`` into a brand-new ``out_dir`` without modifying the vault.

    Mirrors vault-relative paths (e.g. ``wiki/concepts/A.md`` -> ``<out>/wiki/concepts/A.md``).
    Always creates ``out_dir`` itself and refuses any pre-existing path.
    """
    vault_real = Path(vault).resolve()
    if not vault_real.is_dir():
        raise ValidateInputError(f"Vault does not exist or is not a directory: {vault}")

    effective_materialize = validate_export_materialize(materialize)

    normalized_base: str | None = None
    if asset_base_url is not None:
        normalized_base = validate_asset_base_url(asset_base_url)

    out_path = _validate_export_out_dir(vault_real, out_dir)
    wiki_files, source_warnings = _collect_wiki_markdown_files(vault_real)

    asset_rel_paths: set[str] = set()
    asset_by_basename: dict[str, list[str]] = {}
    if normalized_base is not None:
        asset_rel_paths, asset_by_basename = _index_vault_assets_map(vault_real)

    warnings: list[str] = list(source_warnings)
    links_rewritten = 0

    if effective_materialize == "header":
        # Load domain schema and build domain index BEFORE creating out_dir.
        domain_schema = load_domain_schema(vault_real)
        if domain_schema is None:
            raise DomainSchemaError(
                "domain_schema_missing: export-wiki --materialize header requires .octopus-kb/domain-schema.yaml"
            )
        store = ObsidianStore(vault_real)
        pages = store.list_page_records()
        domain_index = build_domain_index(pages, domain_schema)
        export_set = {rel_posix for rel_posix, _ in wiki_files}
        outgoing_by_source: dict[str, list[TypedEdge]] = defaultdict(list)
        for edge in domain_index.typed_edges:
            outgoing_by_source[edge.source_path].append(edge)

        # Read each exported page's raw bytes once, verify consistency with the indexed view,
        # rewrite images in original body first, then insert materialized header.
        rendered_files: list[tuple[str, bytes]] = []
        for rel_posix, src_file in wiki_files:
            try:
                raw_bytes = src_file.read_bytes()
            except OSError as exc:
                raise ValidateInputError(
                    f"export_input_changed: {rel_posix} unreadable after indexing"
                ) from exc
            _verify_export_bytes_match_index(
                rel_posix=rel_posix,
                src_file=src_file,
                raw_bytes=raw_bytes,
                domain_index=domain_index,
            )
            entry = domain_index.entries.get(rel_posix)
            is_materialized = entry is not None and entry.identity_valid
            if normalized_base is None and not is_materialized:
                out_bytes = raw_bytes
            else:
                raw_text = raw_bytes.decode("utf-8")
                if is_materialized:
                    raw_prefix, raw_body = _split_frontmatter_prefix_header(raw_text)
                    if not raw_prefix or raw_prefix + raw_body != raw_text:
                        raise ValidateInputError(
                            f"export_frontmatter_split_mismatch: {rel_posix} "
                            "could not split frontmatter consistently"
                        )
                working_text = raw_text
                if normalized_base is not None:
                    working_text, count, page_warnings = _rewrite_wiki_page_images(
                        working_text,
                        page_rel=rel_posix,
                        vault_real=vault_real,
                        base_url=normalized_base,
                        asset_rel_paths=asset_rel_paths,
                        asset_by_basename=asset_by_basename,
                        frontmatter_splitter=_split_frontmatter_prefix_header,
                    )
                    links_rewritten += count
                    warnings.extend(page_warnings)
                if is_materialized:
                    assert entry is not None
                    newline = _detect_newline_convention(raw_text)
                    header_block = _render_materialized_header(
                        entry,
                        domain_index=domain_index,
                        outgoing_edges=outgoing_by_source.get(rel_posix, ()),
                        export_set=export_set,
                        newline=newline,
                    )
                    working_text = _insert_materialized_header(
                        working_text,
                        header_block,
                        newline=newline,
                    )
                    try:
                        reparsed_fm, _ = parse_document(working_text, strict=True)
                    except FrontmatterError as exc:
                        raise ValidateInputError(
                            f"export_frontmatter_split_mismatch: {rel_posix} "
                            "frontmatter invalid after header insertion"
                        ) from exc
                    if reparsed_fm != entry.page.frontmatter:
                        raise ValidateInputError(
                            f"export_frontmatter_split_mismatch: {rel_posix} "
                            "frontmatter diverged after header insertion"
                        )
                out_bytes = working_text.encode("utf-8")
            rendered_files.append((rel_posix, out_bytes))

        try:
            os.mkdir(out_path)
        except FileExistsError as exc:
            raise ValidateInputError(
                f"export_out_exists:{out_path} (choose a new directory or remove the old export)"
            ) from exc

        known_dirs: set[Path] = {out_path}
        try:
            for rel_posix, out_bytes in rendered_files:
                parts = PurePosixPath(rel_posix).parts
                cur = out_path
                for part in parts[:-1]:
                    cur = cur / part
                    if cur not in known_dirs:
                        os.mkdir(cur)
                        known_dirs.add(cur)
                dest_file = cur / parts[-1]
                _write_exclusive_nofollow(dest_file, out_bytes)
        except Exception as exc:
            raise ValidateRuntimeError(
                f"export_incomplete:{out_path} "
                f"(partial export left in {out_path}; delete it and run again): {exc}"
            ) from exc
    else:
        # Existing materialize == "none" path unchanged (never reads domain schema).
        try:
            os.mkdir(out_path)
        except FileExistsError as exc:
            raise ValidateInputError(
                f"export_out_exists:{out_path} (choose a new directory or remove the old export)"
            ) from exc

        known_dirs = {out_path}
        try:
            for rel_posix, src_file in wiki_files:
                parts = PurePosixPath(rel_posix).parts
                cur = out_path
                for part in parts[:-1]:
                    cur = cur / part
                    if cur not in known_dirs:
                        os.mkdir(cur)
                        known_dirs.add(cur)
                dest_file = cur / parts[-1]
                raw_bytes = src_file.read_bytes()
                if normalized_base is None:
                    out_bytes = raw_bytes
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
                    out_bytes = rewritten.encode("utf-8")
                _write_exclusive_nofollow(dest_file, out_bytes)
        except Exception as exc:
            raise ValidateRuntimeError(
                f"export_incomplete:{out_path} "
                f"(partial export left in {out_path}; delete it and run again): {exc}"
            ) from exc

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


def _verify_export_bytes_match_index(
    *,
    rel_posix: str,
    src_file: Path,
    raw_bytes: bytes,
    domain_index: DomainIndex,
) -> None:
    """Fail with ``ValidateInputError`` if exported page bytes diverged from the indexed view."""
    indexed_page = domain_index.visible_pages.get(rel_posix)
    if indexed_page is None:
        return
    raw_for_parse = (
        raw_bytes.decode("utf-8", errors="replace")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
    )
    parsed_fm, parsed_body = parse_document(raw_for_parse)
    parsed_title = str(parsed_fm.get("title") or src_file.stem)
    if (
        parsed_fm != indexed_page.frontmatter
        or parsed_body != indexed_page.body
        or parsed_title != indexed_page.title
    ):
        raise ValidateInputError(
            f"export_input_changed: {rel_posix} changed between indexing and export"
        )


def _detect_newline_convention(raw_text: str) -> str:
    prefix, _ = _split_frontmatter_prefix_header(raw_text)
    sample = prefix if prefix else raw_text
    for idx, ch in enumerate(sample):
        if ch == "\r":
            if idx + 1 < len(sample) and sample[idx + 1] == "\n":
                return "\r\n"
            return "\r"
        if ch == "\n":
            return "\n"
    return "\n"


def _escape_materialize_value(value: str) -> str:
    """Single-pass value escaping for materialized blockquote lines.

    Order: replace line breaks/control chars with space and collapse spaces;
    escape literal backslashes first (``\\`` -> ``\\\\``), then backslash-escape
    ``[ ] ( ) ! < > ` * _ #`` and a leading ``>`` or ``-``.
    """
    cleaned = "".join(
        " "
        if (ch in ("\n", "\r", "\t") or unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp"))
        else ch
        for ch in value
    )
    collapsed = " ".join(cleaned.split())
    if not collapsed:
        return ""
    out: list[str] = []
    for idx, ch in enumerate(collapsed):
        if ch in _MATERIALIZE_ESCAPE_CHARS or (idx == 0 and ch == "-"):
            out.append("\\")
        out.append(ch)
    return "".join(out)


def _render_materialized_header(
    entry: DomainPageEntry,
    *,
    domain_index: DomainIndex,
    outgoing_edges: list[TypedEdge] | tuple[TypedEdge, ...],
    export_set: set[str],
    newline: str,
) -> str:
    """Render deterministic header blockquote lines for an identity-valid page."""
    assert entry.entity_type is not None and entry.entity_id is not None
    lines: list[str] = [
        f"> entity_type: {_escape_materialize_value(entry.entity_type)}",
        f"> entity_id: {_escape_materialize_value(entry.entity_id)}",
    ]
    if entry.component is not None:
        esc = _escape_materialize_value(entry.component)
        if esc:
            lines.append(f"> component: {esc}")
    if entry.variant is not None:
        esc = _escape_materialize_value(entry.variant)
        if esc:
            lines.append(f"> variant: {esc}")
    if entry.scope_state == "valid" and entry.applies_to:
        scopes = [s for s in (_escape_materialize_value(v) for v in entry.applies_to) if s]
        if scopes:
            lines.append(f"> applies_to: {', '.join(scopes)}")
    raw_aliases = entry.page.frontmatter.get("aliases")
    if isinstance(raw_aliases, list):
        aliases = [
            a
            for a in (
                _escape_materialize_value(item)
                for item in raw_aliases
                if isinstance(item, str) and _is_utf8_encodable(item)
            )
            if a
        ]
        if aliases:
            lines.append(f"> aliases: {', '.join(aliases)}")
    if entry.negative_constraints:
        neg = [
            c
            for c in (_escape_materialize_value(v) for v in entry.negative_constraints)
            if c
        ]
        if neg:
            lines.append(f"> negative_constraints: {', '.join(neg)}")
    for edge in outgoing_edges:
        if edge.target_path not in export_set:
            continue
        target_page = domain_index.visible_pages.get(edge.target_path)
        if target_page is None:
            continue
        if _is_utf8_encodable(target_page.title):
            display_title = target_page.title
        elif _is_utf8_encodable(edge.target_path):
            display_title = edge.target_path
        else:
            display_title = "<unencodable>"
        esc_title = _escape_materialize_value(display_title)
        lines.append(f"> {edge.relation_type}: {esc_title}")
    return newline.join(lines) + newline + newline


def _insert_materialized_header(
    raw_text: str,
    header_block: str,
    *,
    newline: str,
) -> str:
    """Insert ``header_block`` after closing frontmatter delimiter (or after BOM if no frontmatter)."""
    prefix, body = _split_frontmatter_prefix_header(raw_text)
    if prefix:
        sep = "" if prefix.endswith(_SPLITLINES_ENDINGS) else newline
        return prefix + sep + header_block + body
    if raw_text.startswith("\ufeff"):
        return "\ufeff" + header_block + raw_text[1:]
    return header_block + raw_text


def _ancestors_dev_ino(path: Path) -> set[tuple[int, int]]:
    """Return ``(st_dev, st_ino)`` for ``path`` and every ancestor along lexical and resolved chains.

    Any ``OSError`` while resolving or stat'ing an ancestor propagates so callers never skip one.
    """
    ids: set[tuple[int, int]] = set()
    resolved = path.resolve(strict=True)
    bases = (path,) if resolved == path else (path, resolved)
    for base in bases:
        cur = base
        while True:
            st = os.stat(cur)
            ids.add((st.st_dev, st.st_ino))
            if cur.parent == cur:
                break
            cur = cur.parent
    return ids


def _validate_export_out_dir(vault_real: Path, out_dir: str | Path) -> Path:
    raw_str = os.fspath(out_dir)
    if not raw_str:
        raise ValidateInputError(f"export_out_invalid:{out_dir}")
    raw_out = Path(raw_str)
    if ".." in raw_out.parts or ".." in raw_str.replace("\\", "/").split("/"):
        raise ValidateInputError(f"export_out_traversal:{out_dir}")

    abs_out = raw_out if raw_out.is_absolute() else Path(os.getcwd()) / raw_out
    if abs_out.parent == abs_out:
        raise ValidateInputError(
            f"export_out_exists:{abs_out} (choose a new directory or remove the old export)"
        )

    parent = abs_out.parent
    try:
        pst = os.lstat(parent)
    except FileNotFoundError as exc:
        raise ValidateInputError(
            f"export_out_parent_missing:{abs_out} (parent directory does not exist: {parent})"
        ) from exc
    except OSError as exc:
        raise ValidateInputError(f"export_out_unverifiable:{abs_out}: {exc}") from exc

    if stat.S_ISLNK(pst.st_mode):
        raise ValidateInputError(f"export_out_parent_unsafe:{abs_out}:symlink")
    if not stat.S_ISDIR(pst.st_mode):
        raise ValidateInputError(f"export_out_parent_unsafe:{abs_out}:not_directory")

    try:
        vault_st = os.stat(vault_real)
        parent_ancestors = _ancestors_dev_ino(parent)
    except OSError as exc:
        raise ValidateInputError(f"export_out_unverifiable:{abs_out}: {exc}") from exc
    vault_ident = (vault_st.st_dev, vault_st.st_ino)
    if vault_ident in parent_ancestors:
        raise ValidateInputError(f"export_out_inside_vault:{abs_out}")

    try:
        os.lstat(abs_out)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise ValidateInputError(f"export_out_unverifiable:{abs_out}: {exc}") from exc
    else:
        raise ValidateInputError(
            f"export_out_exists:{abs_out} (choose a new directory or remove the old export)"
        )

    return abs_out


def _write_exclusive_nofollow(dest: Path, data: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(dest, flags, 0o666)
    try:
        view = memoryview(data)
        total = 0
        while total < len(view):
            written = os.write(fd, view[total:])
            if written <= 0:
                raise OSError("short write")
            total += written
    finally:
        os.close(fd)


def _collect_wiki_markdown_files(vault_real: Path) -> tuple[list[tuple[str, Path]], list[str]]:
    wiki_root = vault_real / "wiki"
    try:
        st = os.lstat(wiki_root)
    except FileNotFoundError as exc:
        raise ValidateInputError(f"export_wiki_missing:{wiki_root}") from exc
    except OSError as exc:
        raise ValidateRuntimeError(f"export_scan_failed:{wiki_root}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        return [], [f"warning: wiki: skipped symlinked wiki root: {wiki_root}"]
    if not stat.S_ISDIR(st.st_mode):
        raise ValidateInputError(f"export_wiki_not_directory:{wiki_root}")

    collected: list[tuple[str, Path]] = []
    warnings: list[str] = []
    stack: list[Path] = [wiki_root]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as exc:
            raise ValidateRuntimeError(f"export_scan_failed:{cur}: {exc}") from exc
        subdirs: list[Path] = []
        for entry in entries:
            name = entry.name
            if name.startswith("."):
                continue
            candidate = cur / name
            rel = candidate.relative_to(vault_real).as_posix()
            try:
                est = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise ValidateRuntimeError(f"export_scan_failed:{candidate}: {exc}") from exc
            if stat.S_ISLNK(est.st_mode):
                warnings.append(f"warning: {rel}: skipped symlink")
                continue
            if stat.S_ISDIR(est.st_mode):
                subdirs.append(candidate)
                continue
            if not name.endswith(".md"):
                continue
            if not stat.S_ISREG(est.st_mode):
                continue
            try:
                resolved = contained_leaf(vault_real, candidate)
                rst = os.stat(resolved)
            except (VaultRootError, OSError) as exc:
                cause = f"{exc} ({exc.__cause__})" if exc.__cause__ is not None else str(exc)
                raise ValidateRuntimeError(f"export_scan_failed:{candidate}: {cause}") from exc
            if not stat.S_ISREG(rst.st_mode):
                raise ValidateRuntimeError(
                    f"export_scan_failed:{candidate}: no longer a regular file"
                )
            collected.append((rel, resolved))
        for subdir in reversed(subdirs):
            stack.append(subdir)
    collected.sort(key=lambda item: item[0])
    return collected, warnings


def _index_vault_assets_map(vault_real: Path) -> tuple[set[str], dict[str, list[str]]]:
    rel_paths: set[str] = set()
    by_basename: dict[str, list[str]] = {}
    stack: list[Path] = [vault_real]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as exc:
            raise ValidateRuntimeError(f"export_scan_failed:{cur}: {exc}") from exc
        subdirs: list[Path] = []
        for entry in entries:
            name = entry.name
            candidate = cur / name
            try:
                est = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise ValidateRuntimeError(f"export_scan_failed:{candidate}: {exc}") from exc
            if stat.S_ISLNK(est.st_mode):
                if name in _IGNORED_ASSET_DIRS:
                    continue
                try:
                    resolved = candidate.resolve(strict=True)
                    rst = os.stat(resolved)
                except (FileNotFoundError, NotADirectoryError):
                    continue
                except OSError as exc:
                    if exc.errno == errno.ELOOP:
                        continue
                    raise ValidateRuntimeError(f"export_scan_failed:{candidate}: {exc}") from exc
                if not stat.S_ISREG(rst.st_mode) or not resolved.is_relative_to(vault_real):
                    continue
                rel = candidate.relative_to(vault_real).as_posix()
                rel_paths.add(rel)
                by_basename.setdefault(name, []).append(rel)
                continue
            if stat.S_ISDIR(est.st_mode):
                if name not in _IGNORED_ASSET_DIRS:
                    subdirs.append(candidate)
                continue
            if not stat.S_ISREG(est.st_mode):
                continue
            rel = candidate.relative_to(vault_real).as_posix()
            rel_paths.add(rel)
            by_basename.setdefault(name, []).append(rel)
        for subdir in reversed(subdirs):
            stack.append(subdir)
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


def _strip_splitlines_ending(segment: str) -> str:
    if segment.endswith("\r\n"):
        return segment[:-2]
    if segment and segment[-1] in _SPLITLINES_ENDINGS:
        return segment[:-1]
    return segment


def _split_frontmatter_prefix_header(raw_text: str) -> tuple[str, str]:
    """Return ``(frontmatter_prefix, body)`` matching ``parse_document`` line boundaries.

    Used strictly in ``header`` materialization mode; preserves raw bytes and every
    Python ``str.splitlines()`` line ending (LF, CRLF, CR, U+0085, U+2028, U+2029,
    and ASCII vertical/separator controls).
    """
    start = 1 if raw_text.startswith("\ufeff") else 0
    if not (
        raw_text[start : start + 5] == "---\r\n"
        or raw_text[start : start + 4] in ("---\n", "---\r")
    ):
        return "", raw_text

    segs = raw_text[start:].splitlines(keepends=True)
    if not segs or _strip_splitlines_ending(segs[0]) != "---":
        return "", raw_text

    offset = start + len(segs[0])
    for seg in segs[1:]:
        offset += len(seg)
        if _strip_splitlines_ending(seg) == "---":
            return raw_text[:offset], raw_text[offset:]
    return "", raw_text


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


def _unescape_markdown_destination(dest: str) -> str:
    """Decode CommonMark backslash escapes of ASCII punctuation in a link destination."""
    if "\\" not in dest:
        return dest
    out: list[str] = []
    pos = 0
    length = len(dest)
    while pos < length:
        ch = dest[pos]
        if ch == "\\" and pos + 1 < length and dest[pos + 1] in _MD_ESCAPABLE_PUNCT:
            out.append(dest[pos + 1])
            pos += 2
        else:
            out.append(ch)
            pos += 1
    return "".join(out)


def _resolve_relative_image_link(
    dest: str,
    *,
    page_rel: str,
    vault_real: Path,
) -> tuple[str | None, str]:
    """Resolve a Markdown relative image link against ``vault_real``."""
    unescaped = _unescape_markdown_destination(dest)
    if not unescaped or unescaped.startswith("#"):
        return None, "unresolved"
    parsed = urlsplit(unescaped)
    if parsed.scheme or unescaped.startswith("//"):
        return None, "absolute"
    if unescaped.startswith("/") or (
        len(unescaped) >= 2 and unescaped[1] == ":" and unescaped[0].isalpha()
    ):
        return None, "outside"

    page_dir = (vault_real / page_rel).parent
    unquoted = unquote(unescaped)
    candidates = [unquoted]
    if unescaped != unquoted:
        candidates.append(unescaped)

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
    frontmatter_splitter: Callable[[str], tuple[str, str]] = _split_frontmatter_prefix,
) -> tuple[str, int, list[str]]:
    prefix, body = frontmatter_splitter(raw_text)
    warnings: list[str] = []

    raw_candidates: list[tuple[int, int, str, Any]] = []
    for img in parse_markdown_images(body):
        raw_candidates.append((img.span[0], img.span[1], "md", img))

    for link in parse_wikilinks(body):
        if not is_asset_embed(link):
            continue
        suffix = PurePosixPath(link.target.replace("\\", "/")).suffix.casefold()
        if suffix not in _IMAGE_EMBED_EXTS:
            continue
        raw_candidates.append((link.span[0], link.span[1], "embed", link))

    # Keep only disjoint candidate spans; the outermost (earliest start, then longest span) wins.
    raw_candidates.sort(key=lambda item: (item[0], -item[1]))
    disjoint_candidates: list[tuple[int, int, str, Any]] = []
    last_end = -1
    for start, end, kind, obj in raw_candidates:
        if start < last_end:
            continue
        disjoint_candidates.append((start, end, kind, obj))
        last_end = end

    replacements: list[tuple[int, int, str]] = []
    for start, end, kind, obj in disjoint_candidates:
        if kind == "md":
            img = obj
            dest = img.target.strip()
            vault_rel, status = _resolve_relative_image_link(
                dest,
                page_rel=page_rel,
                vault_real=vault_real,
            )
            if status == "ok" and vault_rel is not None:
                url = _encode_asset_url(base_url, vault_rel)
                replacements.append((start, end, f"![{img.alt}]({url}{img.title_part})"))
            elif status == "absolute":
                warnings.append(f"warning: {page_rel}: left absolute image link unchanged: {dest}")
            elif status == "outside":
                warnings.append(f"warning: {page_rel}: image link points outside vault: {dest}")
            else:
                warnings.append(f"warning: {page_rel}: unresolved image link: {dest}")
        else:
            link = obj
            vault_rel, status = _resolve_t2_asset_embed(
                link.target, asset_rel_paths, asset_by_basename
            )
            if status == "ok" and vault_rel is not None:
                url = _encode_asset_url(base_url, vault_rel)
                alt = link.alias if link.alias is not None else PurePosixPath(vault_rel).name
                replacements.append((start, end, f"![{alt}]({url})"))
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

    rewritten_body = body
    for start, end, repl in reversed(replacements):
        rewritten_body = rewritten_body[:start] + repl + rewritten_body[end:]
    return prefix + rewritten_body, len(replacements), warnings
