from __future__ import annotations

from pathlib import Path
from typing import Any

from octopus_kb_compound.apply import validate_proposal_file
from octopus_kb_compound.adapters.obsidian.store import ObsidianStore
from octopus_kb_compound.config import load_config
from octopus_kb_compound.domain_index import (
    build_domain_index,
    load_domain_schema,
    project_domain_nodes,
    typed_edges_for_export,
)
from octopus_kb_compound.envelope import ingest_envelope as _ingest_envelope
from octopus_kb_compound.export import _edges, _nodes, export_wiki_pages
from octopus_kb_compound.graph_query import resolve_entity, step_tree, traverse_graph
from octopus_kb_compound.ingest import generate_raw_page
from octopus_kb_compound.links import build_alias_index
from octopus_kb_compound.lookup import lookup_term
from octopus_kb_compound.neighbors import compute_neighbors
from octopus_kb_compound.profile import load_vault_profile
from octopus_kb_compound.propose import propose_from_raw
from octopus_kb_compound.resolver import require_inside, resolve_vault
from octopus_kb_compound.retrieve import build_retrieval_bundle

DEFAULT_MAX_TEXT_CHARS = 4000


def export_graph(vault: str | Path) -> dict[str, Any]:
    root = resolve_vault(vault)
    domain_schema = load_domain_schema(root)
    store = ObsidianStore(root, load_vault_profile(root))
    pages = store.list_page_records()
    aliases = build_alias_index(pages)
    nodes = _nodes(pages)
    node_ids = {node["id"] for node in nodes}
    edges = _edges(pages, aliases, node_ids)
    if domain_schema is not None:
        domain_index = build_domain_index(pages, domain_schema)
        nodes = project_domain_nodes(nodes, domain_index)
        edges = edges + typed_edges_for_export(domain_index)
    return {
        "nodes": nodes,
        "edges": edges,
        "provenance": {page.path: store.provenance_for(page.path) for page in pages},
    }


def export_wiki(vault: str | Path, out_dir: str | Path) -> dict[str, Any]:
    root = resolve_vault(vault)
    config = load_config(root)
    return export_wiki_pages(
        root,
        out_dir,
        asset_base_url=config.export.asset_base_url,
        materialize=config.export.materialize,
    ).to_dict()


def retrieve_bundle(
    vault: str | Path,
    query: str,
    *,
    max_tokens: int = 1500,
    max_text_chars: int = DEFAULT_MAX_TEXT_CHARS,
) -> dict[str, Any]:
    root = resolve_vault(vault)
    store = ObsidianStore(root)
    bundle = build_retrieval_bundle(root, query, max_tokens=max_tokens, store=store)
    data = bundle.to_dict()
    items: list[dict[str, Any]] = []
    seen: set[str] = set()

    for path in _ordered_paths(data):
        if path in seen:
            continue
        seen.add(path)
        text = store.read_markdown(path)[:max_text_chars] if path else ""
        item = _item_for_path(data, path) or {"path": path, "title": Path(path).stem, "reason": "bundle"}
        items.append(
            {
                "path": path,
                "title": item.get("title") or Path(path).stem,
                "reason": item.get("reason") or "bundle",
                "text": text,
                "tokenEstimate": _estimate_tokens(text),
                "provenance": store.provenance_for(path),
            }
        )

    return {
        "query": data.get("query", query),
        "items": items,
        "warnings": data.get("warnings", []),
        "tokenEstimate": sum(item["tokenEstimate"] for item in items),
        "next": data.get("next", []),
    }


def ingest(
    vault: str | Path,
    markdown: str,
    *,
    title: str | None = None,
    tags: list[str] | None = None,
    lang: str | None = None,
) -> dict[str, Any]:
    root = resolve_vault(vault)
    metadata: dict[str, Any] = {"ingest_method": "alata"}
    if title and title.strip():
        metadata["title"] = title.strip()
    path = generate_raw_page(
        markdown,
        metadata,
        root / "raw",
        lang=lang,
        tags=tags or [],
        vault=root,
    )
    return {"path": path.relative_to(root).as_posix()}


def ingest_envelope(
    vault_id: str,
    manifest: dict,
    parts: list[dict],
    approval: dict | None = None,
    attestation: dict | None = None,
) -> dict[str, Any]:
    return _ingest_envelope(vault_id, manifest, parts, approval, attestation)


def neighbors(vault: str | Path, page: str) -> dict[str, Any]:
    root = resolve_vault(vault)
    require_inside(root, page)
    return compute_neighbors(page, root).to_dict()


def lookup(vault: str | Path, term: str) -> dict[str, Any]:
    return lookup_term(term, resolve_vault(vault)).to_dict()


def graph_resolve(
    vault: str | Path,
    query: str,
    *,
    scope: str | None = None,
    variant: str | None = None,
) -> dict[str, Any]:
    root = resolve_vault(vault)
    return resolve_entity(root, query, scope=scope, variant=variant).payload


def graph_traverse(
    vault: str | Path,
    start: str,
    *,
    max_hops: int = 2,
    relation_types: list[str] | None = None,
    direction: str = "out",
) -> dict[str, Any]:
    root = resolve_vault(vault)
    return traverse_graph(
        root,
        start,
        max_hops=max_hops,
        relation_types=relation_types,
        direction=direction,
    ).payload


def graph_step_tree(
    vault: str | Path,
    tree: str,
    *,
    scope: str | None = None,
    ruled_out: list[str] | None = None,
    confirmed: list[str] | None = None,
) -> dict[str, Any]:
    root = resolve_vault(vault)
    return step_tree(
        root,
        tree,
        scope=scope,
        ruled_out=ruled_out,
        confirmed=confirmed,
    ).payload


def propose(
    vault: str | Path,
    raw_path: str,
    *,
    profile: str | dict[str, Any] | None = None,
) -> dict[str, Any]:
    profile_name: str | None = None
    if profile is None:
        profile_name = None
    elif isinstance(profile, str):
        cleaned = profile.strip()
        if not cleaned:
            raise ValueError("profile name must not be empty")
        profile_name = cleaned
    elif isinstance(profile, dict):
        if profile:
            raise ValueError("profile injection is not allowed; pass a configured profile name")
        profile_name = None
    else:
        raise ValueError("profile must be a configured profile name or null")
    root = resolve_vault(vault)
    source = require_inside(root, raw_path)
    return propose_from_raw(source, root, profile_name=profile_name).to_dict()


def validate(
    vault: str | Path,
    proposal_path: str,
    *,
    apply: bool = False,
    approval: dict[str, Any] | None = None,
) -> dict[str, Any]:
    root = resolve_vault(vault)
    proposal = require_inside(root, proposal_path)
    return validate_proposal_file(proposal, root, apply=apply, approval=approval).to_dict()


def healthcheck(vault: str | Path | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"ok": True}
    if vault is not None:
        payload["vaultExists"] = resolve_vault(vault).exists()
    return payload


def _ordered_paths(data: dict[str, Any]) -> list[str]:
    bundle = data.get("bundle") or {}
    paths: list[str] = []
    paths.extend(bundle.get("schema") or [])
    paths.extend(bundle.get("index") or [])
    for key in ("concepts", "entities", "raw_sources"):
        for item in bundle.get(key) or []:
            if isinstance(item, dict) and item.get("path"):
                paths.append(item["path"])
            elif isinstance(item, str):
                paths.append(item)
    return paths


def _item_for_path(data: dict[str, Any], path: str) -> dict[str, Any] | None:
    bundle = data.get("bundle") or {}
    for key in ("concepts", "entities", "raw_sources"):
        for item in bundle.get(key) or []:
            if isinstance(item, dict) and item.get("path") == path:
                return item
    return None


def _estimate_tokens(text: str) -> int:
    return max(1, (len(text) + 3) // 4) if text else 0
