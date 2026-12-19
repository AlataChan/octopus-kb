from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path
import stat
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
    vault_root: Path | None = None,
    recorded_part_pages: Mapping[str, frozenset[str]] | None = None,
) -> list[LintFinding]:
    """Return CKR-level schema, identity, and alias findings."""

    records = [_page_record(page) for page in pages]
    part_pages = (
        recorded_part_pages
        if recorded_part_pages is not None
        else recorded_part_pages_by_revision(vault_root, provenance_by_path)
    )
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
        if _is_cross_revision_part_group(matched_paths, provenance_by_path, part_pages):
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
            if _is_cross_revision_part_group(canonical_paths, provenance_by_path, part_pages):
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


def recorded_part_pages_by_revision(
    vault_root: Path | None,
    provenance_by_path: Mapping[str, Mapping[str, Any]] | None,
) -> dict[str, frozenset[str]]:
    """Read ``.octopus-kb/revisions/<rev>/bindings.json`` at most once per revision in the view.

    Returns ``{revision_id: frozenset(recorded_part_page_paths)}``. Active pointers are
    never read again; unreadable, symlinked, malformed, or mismatched bindings yield an
    empty set so unknown files remain visible.
    """
    if vault_root is None or provenance_by_path is None:
        return {}
    root = Path(vault_root).resolve()
    revisions_expected_logical: dict[str, set[str]] = {}
    for prov in provenance_by_path.values():
        if not isinstance(prov, Mapping):
            continue
        rev = prov.get("revision_id")
        logical = prov.get("logical_document_id")
        ledger_status = prov.get("ledger_status")
        if (
            isinstance(rev, str)
            and rev
            and isinstance(logical, str)
            and logical
            and isinstance(ledger_status, str)
            and ledger_status
            and ledger_status != "unledgered"
        ):
            revisions_expected_logical.setdefault(rev, set()).add(logical)

    recorded: dict[str, frozenset[str]] = {}
    managed_root = root / ".octopus-kb"
    revisions_root = managed_root / "revisions"
    for rev, logicals in revisions_expected_logical.items():
        if "/" in rev or "\\" in rev or rev in (".", ".."):
            recorded[rev] = frozenset()
            continue
        rev_dir = revisions_root / rev
        bindings_path = rev_dir / "bindings.json"
        try:
            for check_dir in (managed_root, revisions_root, rev_dir):
                dst = os.lstat(check_dir)
                if stat.S_ISLNK(dst.st_mode) or not stat.S_ISDIR(dst.st_mode):
                    raise OSError("unsafe revision directory")
            bst = os.lstat(bindings_path)
            if stat.S_ISLNK(bst.st_mode) or not stat.S_ISREG(bst.st_mode):
                raise OSError("unsafe bindings file")
            data = json.loads(bindings_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            recorded[rev] = frozenset()
            continue
        if not isinstance(data, dict):
            recorded[rev] = frozenset()
            continue
        data_rev = data.get("revision_id")
        data_logical = data.get("logical_document_id")
        raw_parts = data.get("parts")
        if (
            not isinstance(data_rev, str)
            or data_rev != rev
            or not isinstance(data_logical, str)
            or data_logical not in logicals
            or not isinstance(raw_parts, list)
        ):
            recorded[rev] = frozenset()
            continue
        pages: set[str] = set()
        seen_indexes: set[int] = set()
        seen_pages: set[str] = set()
        malformed = False
        for item in raw_parts:
            if not isinstance(item, dict):
                continue
            index = item.get("index")
            part_id = item.get("part_id")
            page = item.get("page")
            valid_index = isinstance(index, int) and not isinstance(index, bool)
            if valid_index:
                if index in seen_indexes:
                    malformed = True
                    break
                seen_indexes.add(index)
            if isinstance(page, str) and page:
                if page in seen_pages:
                    malformed = True
                    break
                seen_pages.add(page)
            if (
                valid_index
                and index >= 0
                and isinstance(part_id, str)
                and bool(part_id.strip())
                and isinstance(page, str)
                and page == f".octopus-kb/revisions/{rev}/{index:04d}.md"
            ):
                pages.add(page)
        recorded[rev] = frozenset() if malformed else frozenset(pages)
    return recorded


def _is_cross_revision_part_group(
    paths: tuple[str, ...],
    provenance_by_path: Mapping[str, Mapping[str, Any]] | None,
    recorded_part_pages: Mapping[str, frozenset[str]] | None = None,
) -> bool:
    """Return True iff every path is a positively identified recorded part of a distinct active revision."""
    if provenance_by_path is None or not recorded_part_pages or len(paths) < 2:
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
        if path not in recorded_part_pages.get(revision_id, frozenset()):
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

