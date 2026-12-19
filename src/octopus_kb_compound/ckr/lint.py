from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from octopus_kb_compound.canonical import _canonical_pages_by_key
from octopus_kb_compound.ckr.models import CanonicalPage
from octopus_kb_compound.links import (
    collect_alias_pages,
    frontmatter_aliases,
    normalize_page_name,
)
from octopus_kb_compound.models import LintFinding, PageRecord
from octopus_kb_compound.schema import validate_frontmatter


def lint_ckr_pages(
    pages: list[CanonicalPage],
    *,
    provenance_by_path: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[LintFinding]:
    """Return CKR-level schema, identity, and alias findings."""

    records = [_page_record(page) for page in pages]
    findings: list[LintFinding] = []
    for page in records:
        for sf in validate_frontmatter(page.frontmatter):
            findings.append(
                LintFinding(
                    code=sf.code,
                    path=page.path,
                    message=f"{sf.field}: {sf.message}",
                )
            )

    alias_pages = collect_alias_pages(records)
    canonical_by_key = _canonical_pages_by_key(records)
    alias_collisions = {
        alias: matched for alias, matched in alias_pages.items() if len(matched) > 1
    }

    for alias, matched in alias_collisions.items():
        matched_paths = tuple(sorted(page.path for page in matched))
        if _is_cross_revision_part_group(matched_paths, provenance_by_path):
            continue
        findings.append(
            LintFinding(
                "ALIAS_COLLISION",
                ",".join(matched_paths),
                f"Alias `{alias}` resolves to multiple pages: {', '.join(matched_paths)}",
                paths=matched_paths,
            )
        )

    for key, canonical_pages in canonical_by_key.items():
        if len(canonical_pages) > 1:
            canonical_paths = tuple(sorted(page.path for page in canonical_pages))
            if _is_cross_revision_part_group(canonical_paths, provenance_by_path):
                continue
            findings.append(
                LintFinding(
                    "DUPLICATE_CANONICAL_PAGE",
                    ",".join(canonical_paths),
                    f"Canonical identity `{key}` is declared by multiple pages.",
                    paths=canonical_paths,
                )
            )

    for page in records:
        frontmatter = page.frontmatter
        role = frontmatter.get("role")
        layer = frontmatter.get("layer")
        summary = frontmatter.get("summary")

        if not role:
            findings.append(LintFinding("MISSING_ROLE", page.path, "Page is missing `role`."))
        if layer == "wiki" and not summary:
            findings.append(LintFinding("MISSING_SUMMARY", page.path, "Wiki page is missing `summary`."))

        findings.extend(
            _lint_frontmatter_aliases(page, alias_pages, alias_collisions, canonical_by_key)
        )

    return findings


def _lint_frontmatter_aliases(
    page: PageRecord,
    alias_pages: dict[str, list[PageRecord]],
    alias_collisions: dict[str, list[PageRecord]],
    canonical_by_key: dict[str, list[PageRecord]],
) -> list[LintFinding]:
    findings: list[LintFinding] = []
    for alias in frontmatter_aliases(page):
        key = normalize_page_name(alias)
        if not key:
            findings.append(LintFinding("UNRESOLVED_ALIAS", page.path, f"Frontmatter alias cannot resolve: {alias!r}"))
            continue

        canonical_targets = [target for target in canonical_by_key.get(key, []) if target.path != page.path]
        if canonical_targets:
            findings.append(
                LintFinding(
                    "CANONICAL_ALIAS_COLLISION",
                    page.path,
                    f"Frontmatter alias `{alias}` collides with canonical page `{canonical_targets[0].title}`.",
                )
            )
            continue

        if key in alias_collisions:
            continue

        matched = alias_pages.get(key, [])
        if len(matched) != 1 or matched[0].path != page.path:
            findings.append(LintFinding("UNRESOLVED_ALIAS", page.path, f"Frontmatter alias does not resolve to this page: {alias}"))
    return findings


def _is_cross_revision_part_group(
    paths: tuple[str, ...],
    provenance_by_path: Mapping[str, Mapping[str, Any]] | None,
) -> bool:
    """Return True iff every path is an active revision part and each comes from a distinct revision."""
    if provenance_by_path is None or len(paths) < 2:
        return False
    revisions: list[str] = []
    for path in paths:
        prov = provenance_by_path.get(path)
        if not isinstance(prov, Mapping):
            return False
        revision_id = prov.get("revision_id")
        logical_id = prov.get("logical_document_id")
        ledger_status = prov.get("ledger_status")
        if (
            not isinstance(revision_id, str)
            or not revision_id
            or not isinstance(logical_id, str)
            or not logical_id
            or not isinstance(ledger_status, str)
            or not ledger_status
            or ledger_status == "unledgered"
        ):
            return False
        revisions.append(revision_id)
    return len(set(revisions)) == len(revisions)


def _page_record(page: CanonicalPage) -> PageRecord:
    path = page.storage.locator if page.storage is not None else page.ref.id
    return PageRecord(
        path=path,
        title=page.title,
        body=page.body,
        frontmatter=dict(page.metadata),
    )

