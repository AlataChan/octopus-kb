from __future__ import annotations

import os
from pathlib import Path, PurePosixPath

from octopus_kb_compound.links import (
    build_page_link_index,
    is_asset_embed,
    parse_wikilinks,
)
from octopus_kb_compound.models import LintFinding, PageRecord

_IGNORED_ASSET_DIRS = frozenset({".octopus-kb", ".git", ".venv", "__pycache__"})


def lint_obsidian_pages(
    pages: list[PageRecord],
    *,
    vault_root: Path | None = None,
) -> list[LintFinding]:
    """Return Obsidian-specific wikilink, embed asset, and orphan findings."""

    findings: list[LintFinding] = []
    page_index = build_page_link_index(pages)
    inbound_counts = {page.path: 0 for page in pages}
    asset_rel_paths, asset_basenames = _index_vault_assets(vault_root)

    for page in pages:
        for link in parse_wikilinks(page.body):
            # Same-page heading/block reference (e.g. [[#Overview]], [[#^b1]])
            if not link.target:
                continue

            if is_asset_embed(link):
                if _should_ignore_embed_target(link.target):
                    continue
                status = _check_asset_embed(link.target, asset_rel_paths, asset_basenames)
                if status == "ok":
                    continue
                if status == "ambiguous":
                    findings.append(
                        LintFinding(
                            "BROKEN_LINK",
                            page.path,
                            f"Missing embed (ambiguous basename): ![[{link.target}]]",
                        )
                    )
                else:
                    findings.append(
                        LintFinding(
                            "BROKEN_LINK",
                            page.path,
                            f"Missing embed: ![[{link.target}]]",
                        )
                    )
                continue

            if _should_ignore_link_target(link.target):
                continue

            target = page_index.resolve_link(link, source_page=page)
            if target is None:
                if link.is_embed:
                    findings.append(
                        LintFinding(
                            "BROKEN_LINK",
                            page.path,
                            f"Missing embed: ![[{link.target}]]",
                        )
                    )
                else:
                    findings.append(
                        LintFinding(
                            "BROKEN_LINK",
                            page.path,
                            f"Broken wikilink: [[{link.target}]]",
                        )
                    )
                continue
            inbound_counts[target.path] += 1

    for page in pages:
        if page.frontmatter.get("role") == "concept" and inbound_counts.get(page.path, 0) == 0:
            findings.append(LintFinding("ORPHAN_PAGE", page.path, "Concept page has no inbound wikilinks."))

    return findings


def _index_vault_assets(vault_root: Path | None) -> tuple[set[str], dict[str, int]]:
    if vault_root is None:
        return set(), {}
    root = Path(vault_root)
    if not root.is_dir():
        return set(), {}
    root_resolved = root.resolve()
    rel_paths: set[str] = set()
    basenames: dict[str, int] = {}

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [
            d
            for d in dirnames
            if d not in _IGNORED_ASSET_DIRS and not (Path(dirpath) / d).is_symlink()
        ]
        current_dir = Path(dirpath)
        for filename in filenames:
            candidate = current_dir / filename
            try:
                resolved = candidate.resolve(strict=True)
                if not resolved.is_file() or not resolved.is_relative_to(root_resolved):
                    continue
            except OSError:
                continue
            rel = candidate.relative_to(root).as_posix()
            rel_paths.add(rel)
            basenames[filename] = basenames.get(filename, 0) + 1

    return rel_paths, basenames


def _check_asset_embed(
    raw_target: str,
    rel_paths: set[str],
    basenames: dict[str, int],
) -> str:
    cleaned = raw_target.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    if not cleaned:
        return "missing"
    parts = PurePosixPath(cleaned).parts
    if ".." in parts:
        return "missing"
    if cleaned in rel_paths:
        return "ok"
    if "/" not in cleaned:
        count = basenames.get(cleaned, 0)
        if count == 1:
            return "ok"
        if count > 1:
            return "ambiguous"
    return "missing"


def _should_ignore_embed_target(target: str) -> bool:
    if "[" in target or "]" in target or "\n" in target:
        return True
    if '"' in target or "'" in target:
        return True
    return False


def _should_ignore_link_target(target: str) -> bool:
    if target.endswith("/"):
        return True
    if "[" in target or "]" in target:
        return True
    if '"' in target or "'" in target:
        return True
    if "\n" in target:
        return True
    if "," in target and "/" not in target and ".md" not in target:
        segments = [segment.strip() for segment in target.split(",")]
        if segments and all(segment and segment == segment.lower() for segment in segments):
            return True
    if not any(char.isalpha() for char in target):
        return True
    return False
