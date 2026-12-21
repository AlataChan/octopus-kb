from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from octopus_kb_compound.adapters.obsidian.store import ObsidianStore
from octopus_kb_compound.canonical import _canonical_key
from octopus_kb_compound.domain_index import (
    build_domain_index,
    domain_neighbor_entries,
    load_domain_schema,
)
from octopus_kb_compound.links import (
    PageLinkIndex,
    build_page_link_index,
    frontmatter_aliases,
    is_asset_embed,
    parse_wikilinks,
)
from octopus_kb_compound.models import PageRecord
from octopus_kb_compound.resolver import require_inside, resolve_vault


@dataclass(frozen=True, slots=True)
class NeighborsResult:
    page: str
    inbound: list[dict]
    outbound: list[dict]
    aliases: list[str]
    canonical_identity: str | None
    next: list[str]
    provenance: dict

    def to_dict(self) -> dict:
        return {
            "page": self.page,
            "inbound": self.inbound,
            "outbound": self.outbound,
            "aliases": self.aliases,
            "canonical_identity": self.canonical_identity,
            "next": self.next,
            "provenance": self.provenance,
        }


def compute_neighbors(page_rel_path: str | Path, vault: Path | str) -> NeighborsResult:
    root = resolve_vault(vault)
    resolved_page = require_inside(root, page_rel_path)
    normalized_path = resolved_page.relative_to(root).as_posix()
    domain_schema = load_domain_schema(root)

    store = ObsidianStore(root)
    pages = store.list_page_records()
    target = _page_by_path(pages, normalized_path)
    if target is None:
        raise ValueError(f"Page not found in vault: {normalized_path}")

    page_index = build_page_link_index(pages)

    inbound = _inbound_neighbors(pages, target, page_index)
    outbound = _outbound_neighbors(target, page_index)
    if domain_schema is not None:
        domain_index = build_domain_index(pages, domain_schema)
        rel_inbound, rel_outbound = domain_neighbor_entries(target.path, domain_index)
        inbound = inbound + rel_inbound
        outbound = outbound + rel_outbound
    return NeighborsResult(
        page=target.path,
        inbound=inbound,
        outbound=outbound,
        aliases=frontmatter_aliases(target),
        canonical_identity=_canonical_identity(target),
        next=[f'octopus-kb impacted-pages "{target.path}" --vault "{vault}" --json'],
        provenance=store.provenance_for(target.path),
    )


def _page_by_path(pages: list[PageRecord], path: str) -> PageRecord | None:
    for page in pages:
        if page.path == path:
            return page
    return None


def _inbound_neighbors(
    pages: list[PageRecord],
    target: PageRecord,
    page_index: PageLinkIndex,
) -> list[dict]:
    inbound: list[dict] = []
    for page in pages:
        if page.path == target.path:
            continue
        count = 0
        for link in parse_wikilinks(page.body):
            if not link.target or is_asset_embed(link):
                continue
            resolved = page_index.resolve_link(link, source_page=page)
            if resolved is not None and resolved.path == target.path:
                count += 1
        if count:
            inbound.append({"path": page.path, "via": "wikilink", "count": count})
    return sorted(inbound, key=lambda item: (-item["count"], item["path"]))


def _outbound_neighbors(
    target: PageRecord,
    page_index: PageLinkIndex,
) -> list[dict]:
    outbound: list[dict] = []
    for link in parse_wikilinks(target.body):
        if not link.target or is_asset_embed(link):
            continue
        resolved = page_index.resolve_link(link, source_page=target)
        if resolved is not None:
            outbound.append({"path": resolved.path, "via": "wikilink"})

    related = target.frontmatter.get("related_entities", [])
    if isinstance(related, list):
        for item in related:
            resolved = page_index.resolve_target(str(item))
            if resolved is not None:
                outbound.append({"path": resolved.path, "via": "related_entities"})

    return sorted(_dedupe_outbound(outbound), key=lambda item: (item["path"], item["via"]))


def _dedupe_outbound(outbound: list[dict]) -> list[dict]:
    result: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for item in outbound:
        key = (item["path"], item["via"])
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


def _canonical_identity(page: PageRecord) -> str | None:
    if not _canonical_key(page):
        return None
    value = page.frontmatter.get("canonical_name") or page.frontmatter.get("title") or page.title
    if value is None:
        return None
    return " ".join(str(value).strip().casefold().split())
