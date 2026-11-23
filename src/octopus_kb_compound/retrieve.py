from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from octopus_kb_compound.adapters.obsidian.store import ObsidianStore
from octopus_kb_compound.links import build_alias_index, extract_wikilinks, frontmatter_aliases, normalize_page_name
from octopus_kb_compound.models import PageRecord


@dataclass(slots=True)
class RetrievalBundle:
    query: str
    schema: str | None
    index: str | None
    concepts: list[str]
    entities: list[str]
    raw_sources: list[str]
    ordered_pages: list[str]
    warnings: list[dict[str, str]] = field(default_factory=list)
    token_estimate: int = 0
    concept_items: list[dict[str, str]] = field(default_factory=list)
    entity_items: list[dict[str, str]] = field(default_factory=list)
    raw_source_items: list[dict[str, str]] = field(default_factory=list)
    next: list[str] = field(default_factory=list)

    terms: list[str] | None = None
    match: str | None = None

    def to_dict(self) -> dict:
        result = {
            "query": self.query,
            "bundle": {
                "schema": [self.schema] if self.schema else [],
                "index": [self.index] if self.index else [],
                "concepts": self.concept_items,
                "entities": self.entity_items,
                "raw_sources": self.raw_source_items,
            },
            "warnings": self.warnings,
            "token_estimate": self.token_estimate,
            "next": self.next,
        }
        if self.terms is not None:
            result.update(terms=list(self.terms), match=self.match)
        return result


def build_retrieval_bundle(
    vault: str | Path,
    query: str | None = None,
    *,
    terms: list[str] | None = None,
    match: str | None = None,
    max_tokens: int = 0,
    store: ObsidianStore | None = None,
) -> RetrievalBundle:
    terms, match = _validate_query(query, terms, match)
    if terms is not None:
        query = " ".join(terms)
    root = Path(vault)
    store = store or ObsidianStore(root)
    pages = store.list_page_records()
    alias_index = build_alias_index(pages)
    by_title = {page.title: page for page in pages}
    markdown_by_path = store.markdown_by_path(pages)

    warnings: list[dict[str, str]] = []
    schema = _first_path_by_role_or_path(pages, "schema", "AGENTS.md")
    index = _first_path_by_role_or_path(pages, "index", "wiki/INDEX.md")
    if index is None:
        warnings.append(
            {
                "code": "NO_INDEX",
                "message": "wiki/INDEX.md is missing from the vault.",
            }
        )

    concepts = (
        _matching_terms(pages, terms, match, role="concept")
        if terms is not None else _matching_concepts(pages, query)
    )
    entity_matches = _related_entities(concepts, alias_index, by_title)
    entities = [page for page, _reason in entity_matches]
    raw_sources = (
        _matching_terms(pages, terms, match, role="raw_source")
        if terms is not None else _raw_sources(pages, query, concepts)
    )
    concept_items = [
        _page_item(page, "term_match" if terms is not None else _concept_reason(page, query), store)
        for page in concepts
    ]
    entity_items = [_page_item(page, reason, store) for page, reason in entity_matches]
    raw_source_items = [
        _page_item(page, "term_match" if terms is not None else ("backlink" if concepts else "title_match"), store)
        for page in raw_sources
    ]
    ordered = _dedupe([schema, index] + [p.path for p in concepts] + [p.path for p in entities] + [p.path for p in raw_sources])
    bundle = RetrievalBundle(
        query=query,
        terms=terms,
        match=match,
        schema=schema,
        index=index,
        concepts=[page.path for page in concepts],
        entities=[page.path for page in entities],
        raw_sources=[page.path for page in raw_sources],
        ordered_pages=ordered,
        warnings=warnings,
        concept_items=concept_items,
        entity_items=entity_items,
        raw_source_items=raw_source_items,
        next=[
            f'octopus-kb impacted-pages "{page.path}" --vault "{root}"'
            for page in concepts
        ],
    )
    bundle.token_estimate = _token_estimate(bundle, markdown_by_path)
    if max_tokens > 0:
        _trim_bundle(bundle, markdown_by_path, max_tokens)
    return bundle


def _validate_query(
    query: str | None, terms: list[str] | None, match: str | None
) -> tuple[list[str] | None, str | None]:
    if terms is None:
        if query is None:
            raise ValueError("Provide a query or at least one --term.")
        if not isinstance(query, str):
            raise ValueError("query must be a string.")
        if match is not None:
            raise ValueError("--match requires --term; it cannot be used with a query.")
        return None, None
    if query is not None:
        raise ValueError("query and --term are mutually exclusive.")
    if not isinstance(terms, list) or not terms:
        raise ValueError("terms must be a non-empty list of strings.")
    cleaned: list[str] = []
    for term in terms:
        if not isinstance(term, str) or not normalize_page_name(term):
            raise ValueError("Each --term must contain letters or numbers, not just whitespace or punctuation.")
        term = term.strip()
        if term not in cleaned:
            cleaned.append(term)
    if match is not None and match not in ("all", "any"):
        raise ValueError("--match must be all or any.")
    return cleaned, match or "all"


def _concept_matches(page: PageRecord, query: str) -> bool:
    key = normalize_page_name(query)
    return (
        key in normalize_page_name(page.title)
        or key in {normalize_page_name(alias) for alias in frontmatter_aliases(page)}
        or query.casefold() in page.body.casefold()
    )


def _matching_terms(
    pages: list[PageRecord], terms: list[str], match: str, *, role: str
) -> list[PageRecord]:
    matches: list[tuple[PageRecord, int]] = []
    for page in pages:
        if page.frontmatter.get("role") != role:
            continue
        count = sum(
            _concept_matches(page, term) if role == "concept"
            else term.casefold() in page.body.casefold()
            for term in terms
        )
        accepted = count == len(terms) if match == "all" else count > 0
        if accepted:
            matches.append((page, count))
    matches.sort(key=lambda item: (-item[1] if match == "any" else 0, item[0].path))
    return [page for page, _count in matches]


def _touch_marker(vault: Path) -> None:
    marker = vault / ".octopus-kb" / ".retrieve-bundle-marker"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()


def _first_path_by_role_or_path(
    pages: list[PageRecord], role: str, fallback_path: str
) -> str | None:
    for page in pages:
        if page.frontmatter.get("role") == role:
            return page.path
    for page in pages:
        if page.path == fallback_path:
            return page.path
    return None


def _matching_concepts(pages: list[PageRecord], query: str) -> list[PageRecord]:
    query_key = normalize_page_name(query)
    query_lower = query.casefold()
    concepts = [
        page
        for page in pages
        if page.frontmatter.get("role") == "concept"
        and (
            query_key == normalize_page_name(page.title)
            or query_key in normalize_page_name(page.title)
            or query_key in {normalize_page_name(alias) for alias in frontmatter_aliases(page)}
            or query_lower in page.body.casefold()
        )
    ]
    return sorted(concepts, key=lambda page: page.path)


def _related_entities(
    concepts: list[PageRecord],
    alias_index: dict[str, str],
    by_title: dict[str, PageRecord],
) -> list[tuple[PageRecord, str]]:
    entities: list[tuple[PageRecord, str]] = []
    for concept in concepts:
        for name in _frontmatter_entity_names(concept):
            page = _entity_page_for_name(name, alias_index, by_title)
            if page is not None:
                entities.append((page, "related_entities"))
        for name in extract_wikilinks(concept.body):
            page = _entity_page_for_name(name, alias_index, by_title)
            if page is not None:
                entities.append((page, "backlink"))
    return sorted(_dedupe_entity_matches(entities), key=lambda item: item[0].path)


def _frontmatter_entity_names(page: PageRecord) -> list[str]:
    names: list[str] = []
    related = page.frontmatter.get("related_entities", [])
    if isinstance(related, list):
        names.extend(str(item) for item in related)
    return names


def _entity_page_for_name(
    name: str,
    alias_index: dict[str, str],
    by_title: dict[str, PageRecord],
) -> PageRecord | None:
    title = alias_index.get(normalize_page_name(name))
    page = by_title.get(title or "")
    if page is not None and page.frontmatter.get("role") == "entity":
        return page
    return None


def _raw_sources(pages: list[PageRecord], query: str, concepts: list[PageRecord]) -> list[PageRecord]:
    raw_pages = [page for page in pages if page.frontmatter.get("role") == "raw_source"]
    if concepts:
        return sorted(raw_pages, key=lambda page: page.path)
    query_lower = query.casefold()
    return sorted([page for page in raw_pages if query_lower in page.body.casefold()], key=lambda page: page.path)


def _dedupe(values: list[str | None]) -> list[str]:
    result: list[str] = []
    for value in values:
        if value and value not in result:
            result.append(value)
    return result


def _dedupe_entity_matches(
    entities: list[tuple[PageRecord, str]],
) -> list[tuple[PageRecord, str]]:
    result: list[tuple[PageRecord, str]] = []
    seen: set[str] = set()
    for page, reason in entities:
        if page.path in seen:
            continue
        seen.add(page.path)
        result.append((page, reason))
    return result


def _concept_reason(page: PageRecord, query: str) -> str:
    query_key = normalize_page_name(query)
    title_key = normalize_page_name(page.title)
    if query_key == title_key or query_key in title_key:
        return "title_match"
    aliases = {normalize_page_name(alias) for alias in frontmatter_aliases(page)}
    if query_key in aliases:
        return "alias_match"
    return "backlink"


def _page_item(page: PageRecord, reason: str, store: ObsidianStore) -> dict:
    return {
        "path": page.path,
        "title": page.title,
        "reason": reason,
        "provenance": store.provenance_for(page.path),
    }


def _markdown_by_path(root: Path, pages: list[PageRecord]) -> dict[str, str]:
    result: dict[str, str] = {}
    for page in pages:
        result[page.path] = (root / page.path).read_text(
            encoding="utf-8", errors="replace"
        )
    return result


def _token_estimate(bundle: RetrievalBundle, markdown_by_path: dict[str, str]) -> int:
    total_chars = sum(
        len(markdown_by_path[path])
        for path in bundle.ordered_pages
        if path in markdown_by_path
    )
    return (total_chars + 3) // 4


def _trim_bundle(
    bundle: RetrievalBundle,
    markdown_by_path: dict[str, str],
    max_tokens: int,
) -> None:
    while bundle.raw_sources and bundle.token_estimate > max_tokens:
        bundle.raw_sources.pop()
        bundle.raw_source_items.pop()
        bundle.ordered_pages = _ordered_after_trim(bundle)
        bundle.token_estimate = _token_estimate(bundle, markdown_by_path)

    while bundle.entities and bundle.token_estimate > max_tokens:
        bundle.entities.pop()
        bundle.entity_items.pop()
        bundle.ordered_pages = _ordered_after_trim(bundle)
        bundle.token_estimate = _token_estimate(bundle, markdown_by_path)


def _ordered_after_trim(bundle: RetrievalBundle) -> list[str]:
    return _dedupe(
        [bundle.schema, bundle.index]
        + bundle.concepts
        + bundle.entities
        + bundle.raw_sources
    )
