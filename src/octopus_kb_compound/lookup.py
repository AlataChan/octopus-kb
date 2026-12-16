from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from octopus_kb_compound.adapters.obsidian.store import ObsidianStore
from octopus_kb_compound.canonical import _canonical_pages_by_key
from octopus_kb_compound.links import (
    build_page_link_index,
    frontmatter_aliases,
    is_explicit_path_target,
    normalize_page_name,
)
from octopus_kb_compound.models import PageRecord


@dataclass(frozen=True, slots=True)
class LookupResult:
    term: str
    canonical: dict | None
    aliases: list[dict]
    ambiguous: bool
    collisions: list[str]
    next: list[str]

    def to_dict(self) -> dict:
        return {
            "term": self.term,
            "canonical": self.canonical,
            "aliases": self.aliases,
            "ambiguous": self.ambiguous,
            "collisions": self.collisions,
            "next": self.next,
        }


def lookup_term(term: str, vault: Path) -> LookupResult:
    store = ObsidianStore(vault)
    pages = store.list_page_records()
    page_index = build_page_link_index(pages)

    # Explicit vault-relative path resolves by exact path first; never falls through
    # to separator-stripping alias/title normalization (only exact verbatim title/alias
    # matches such as slash-containing envelope part IDs remain reachable).
    if is_explicit_path_target(term):
        explicit = page_index.resolve_explicit_path(term)
        if explicit is None:
            verbatim = _exact_verbatim_title_or_alias_matches(term, pages)
            if len(verbatim) > 1:
                return LookupResult(
                    term=term,
                    canonical=None,
                    aliases=[],
                    ambiguous=True,
                    collisions=sorted(page.path for page in verbatim),
                    next=[],
                )
            if len(verbatim) == 1:
                explicit = verbatim[0]
        if explicit is None:
            return LookupResult(
                term=term,
                canonical=None,
                aliases=[],
                ambiguous=False,
                collisions=[],
                next=[f'octopus-kb suggest-links <page> --vault "{vault}"'],
            )
        canonical = _canonical_payload(explicit)
        canonical["provenance"] = store.provenance_for(explicit.path)
        return LookupResult(
            term=term,
            canonical=canonical,
            aliases=[{"text": term, "resolves_to": explicit.path}],
            ambiguous=False,
            collisions=[],
            next=[
                f'octopus-kb retrieve-bundle "{explicit.path}" --vault "{vault}" --json',
                f'octopus-kb neighbors "{explicit.path}" --vault "{vault}" --json',
            ],
        )

    key = normalize_page_name(term)
    matched_alias_pages = page_index.alias_pages.get(key, [])
    if len(matched_alias_pages) > 1:
        collisions = sorted(page.path for page in matched_alias_pages)
        return LookupResult(
            term=term,
            canonical=None,
            aliases=[],
            ambiguous=True,
            collisions=collisions,
            next=[],
        )

    canonical_by_key = _canonical_pages_by_key(pages)
    canonical_matches = canonical_by_key.get(key, [])
    if len(canonical_matches) > 1:
        return LookupResult(
            term=term,
            canonical=None,
            aliases=[],
            ambiguous=True,
            collisions=sorted(page.path for page in canonical_matches),
            next=[],
        )

    target_page = matched_alias_pages[0] if len(matched_alias_pages) == 1 else None
    alias_rows: list[dict] = []
    if target_page is not None:
        alias_rows.append({"text": term, "resolves_to": target_page.path})
    elif len(canonical_matches) == 1:
        target_page = canonical_matches[0]

    if target_page is None:
        return LookupResult(
            term=term,
            canonical=None,
            aliases=[],
            ambiguous=False,
            collisions=[],
            next=[f'octopus-kb suggest-links <page> --vault "{vault}"'],
        )

    canonical = _canonical_payload(target_page)
    canonical["provenance"] = store.provenance_for(target_page.path)
    return LookupResult(
        term=term,
        canonical=canonical,
        aliases=alias_rows,
        ambiguous=False,
        collisions=[],
        next=[
            f'octopus-kb retrieve-bundle "{target_page.path}" --vault "{vault}" --json',
            f'octopus-kb neighbors "{target_page.path}" --vault "{vault}" --json',
        ],
    )


def _exact_verbatim_title_or_alias_matches(
    term: str, pages: list[PageRecord]
) -> list[PageRecord]:
    stripped = term.strip()
    if not stripped:
        return []
    matches: list[PageRecord] = []
    for page in pages:
        candidates = [page.title]
        canonical_name = page.frontmatter.get("canonical_name")
        if isinstance(canonical_name, str) and canonical_name:
            candidates.append(canonical_name)
        candidates.extend(frontmatter_aliases(page))
        if any(candidate.strip() == stripped for candidate in candidates):
            matches.append(page)
    return matches


def _canonical_payload(page: PageRecord) -> dict:
    return {
        "path": page.path,
        "title": page.title,
        "source_of_truth": page.frontmatter.get("source_of_truth"),
    }
