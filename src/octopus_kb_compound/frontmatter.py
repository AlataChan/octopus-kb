from __future__ import annotations

import textwrap
from typing import Any

import yaml

from octopus_kb_compound.models import PageMeta
from octopus_kb_compound.yamlcodec import dump_frontmatter_styled, load_frontmatter


class FrontmatterError(ValueError):
    pass


_PLAIN_PAGE_META_KEYS = frozenset({"type", "lang", "role", "layer"})


def render_frontmatter(meta: PageMeta) -> str:
    data: dict[str, Any] = {
        "title": meta.title,
        "type": meta.page_type,
        "lang": meta.lang,
    }
    if meta.role:
        data["role"] = meta.role
    if meta.layer:
        data["layer"] = meta.layer
    if meta.canonical_name:
        data["canonical_name"] = meta.canonical_name
    if meta.status:
        data["status"] = meta.status
    if meta.source_of_truth:
        data["source_of_truth"] = meta.source_of_truth
    if meta.workflow:
        data["workflow"] = list(meta.workflow)
    if meta.authors:
        data["authors"] = list(meta.authors)
    if meta.aliases:
        data["aliases"] = list(meta.aliases)
    if meta.related_entities:
        data["related_entities"] = list(meta.related_entities)
    if meta.changelog:
        data["changelog"] = list(meta.changelog)
    if meta.publisher:
        data["publisher"] = meta.publisher
    if meta.published:
        data["published"] = meta.published
    data["tags"] = list(meta.tags) if meta.tags else []
    if meta.source_url:
        data["source_url"] = meta.source_url
    if meta.source_file:
        data["source_file"] = meta.source_file
    if meta.source_sha256:
        data["source_sha256"] = meta.source_sha256
    if meta.original_format:
        data["original_format"] = meta.original_format
    if meta.ingest_method:
        data["ingest_method"] = meta.ingest_method
    if meta.asset_count is not None and not isinstance(meta.asset_count, bool):
        data["asset_count"] = int(meta.asset_count)
    if meta.images_dropped is not None:
        if isinstance(meta.images_dropped, bool):
            data["images_dropped"] = str(meta.images_dropped)
        elif isinstance(meta.images_dropped, int):
            data["images_dropped"] = meta.images_dropped
        else:
            data["images_dropped"] = str(meta.images_dropped)
    if (
        meta.images_unsupported is not None
        and not isinstance(meta.images_unsupported, bool)
        and int(meta.images_unsupported) > 0
    ):
        data["images_unsupported"] = int(meta.images_unsupported)
    if meta.fetched_at:
        data["fetched_at"] = meta.fetched_at
    if meta.converted_at:
        data["converted_at"] = meta.converted_at

    literal_keys: frozenset[str] = frozenset()
    if meta.summary is not None:
        summary = meta.summary.strip()
        if summary:
            wrapped = "\n".join(textwrap.wrap(summary, width=72)) + "\n"
            data["summary"] = wrapped
            literal_keys = frozenset({"summary"})
        else:
            data["summary"] = ""

    payload = dump_frontmatter_styled(
        data,
        quote_strings=True,
        plain_keys=_PLAIN_PAGE_META_KEYS,
        literal_keys=literal_keys,
    )
    return f"---\n{payload}---"


def _strip_bom_and_normalize(raw: str) -> str:
    text = raw[1:] if raw.startswith("\ufeff") else raw
    return text.replace("\r\n", "\n").replace("\r", "\n")


def has_frontmatter_delimiter(raw: str) -> bool:
    """Return True if ``raw`` starts with a YAML frontmatter opening delimiter (after optional UTF-8 BOM)."""
    return _strip_bom_and_normalize(raw).startswith("---\n")


def parse_document(raw: str, *, strict: bool = False) -> tuple[dict, str]:
    normalized = _strip_bom_and_normalize(raw)
    if not normalized.startswith("---\n"):
        return {}, raw

    lines = normalized.splitlines()
    fm_lines: list[str] = []
    end = None
    for idx, line in enumerate(lines[1:], start=1):
        if line == "---":
            end = idx
            break
        fm_lines.append(line)

    if end is None:
        if strict:
            raise FrontmatterError("frontmatter opened but never closed")
        return {}, raw

    try:
        fm_text = ("\n".join(fm_lines) + "\n") if fm_lines else ""
        frontmatter = load_frontmatter(fm_text, empty_value_as_list=True)
    except (yaml.YAMLError, ValueError) as exc:
        if strict:
            raise FrontmatterError(f"invalid frontmatter: {exc}") from exc
        return {}, raw

    body = "\n".join(lines[end + 1 :])
    return frontmatter, body
