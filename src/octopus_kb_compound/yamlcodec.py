"""Unified PyYAML frontmatter codec.

Provides a custom BaseLoader subclass that keeps every plain scalar as a string
(no implicit int/float/bool/null/timestamp resolution), strips a leading UTF-8
BOM, preserves clip-chomped block scalar semantics, and rejects duplicate or
unhashable mapping keys.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import yaml


class FrontmatterLoader(yaml.BaseLoader):
    """PyYAML BaseLoader tailored for Markdown frontmatter and vault profiles.

    - Keeps every plain scalar as a string (no implicit int/float/bool/null/timestamp).
    - Rejects duplicate and unhashable mapping keys.
    - Drops one trailing newline from clip-chomped block scalars (``|`` / ``>``)
      to preserve v0.6 reading semantics while leaving keep (``|+``/``>+``),
      strip (``|-``/``>-``), plain, and quoted scalars untouched.
    - Optionally maps empty plain root-level values (e.g. ``e:``) to ``[]`` for
      ``parse_document`` compatibility with v0.6.
    """

    def __init__(self, stream: Any, *, empty_value_as_list: bool = False) -> None:
        super().__init__(stream)
        self._empty_value_as_list = empty_value_as_list
        self._last_block_chomping: bool | None = None
        self._block_chomping: dict[int, bool | None] = {}
        self._dropped_clip_ends: set[int] = set()
        self._root_mapping: yaml.MappingNode | None = None
        self._top_level_clip_keys: set[str] = set()

    def scan_block_scalar_indicators(
        self, start_mark: yaml.Mark
    ) -> tuple[bool | None, int | None]:
        chomping, increment = super().scan_block_scalar_indicators(start_mark)
        self._last_block_chomping = chomping
        return chomping, increment

    def scan_block_scalar(self, style: str) -> yaml.ScalarToken:
        self._last_block_chomping = None
        token = super().scan_block_scalar(style)
        self._block_chomping[token.end_mark.index] = self._last_block_chomping
        return token

    def construct_scalar(self, node: yaml.ScalarNode) -> str:
        value = super().construct_scalar(node)
        if node.style in ("|", ">"):
            end_idx = node.end_mark.index
            if (
                end_idx in self._block_chomping
                and self._block_chomping[end_idx] is None
                and value.endswith("\n")
            ):
                self._dropped_clip_ends.add(end_idx)
                return value[:-1]
        return value

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        if not isinstance(node, yaml.MappingNode):
            raise yaml.constructor.ConstructorError(
                None,
                None,
                f"expected a mapping node, but found {node.id}",
                node.start_mark,
            )
        mapping: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            try:
                already = key in mapping
            except TypeError as exc:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    "found unacceptable key (unhashable)",
                    key_node.start_mark,
                ) from exc
            if already:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"found duplicate key {key!r}",
                    key_node.start_mark,
                )
            if (
                node is self._root_mapping
                and self._empty_value_as_list
                and isinstance(value_node, yaml.ScalarNode)
                and value_node.style is None
                and value_node.value == ""
            ):
                mapping[key] = []
                continue
            mapping[key] = self.construct_object(value_node, deep=deep)
            if (
                node is self._root_mapping
                and isinstance(key, str)
                and isinstance(value_node, yaml.ScalarNode)
                and value_node.end_mark.index in self._dropped_clip_ends
            ):
                self._top_level_clip_keys.add(key)
        return mapping


def compose_frontmatter(
    text: str,
    *,
    empty_value_as_list: bool = False,
) -> tuple[yaml.MappingNode | None, dict[str, Any], frozenset[str]]:
    """Compose and construct YAML frontmatter, returning ``(root_node, mapping, clip_keys)``."""
    if text.startswith("\ufeff"):
        text = text[1:]
    loader = FrontmatterLoader(text, empty_value_as_list=empty_value_as_list)
    try:
        root = loader.get_single_node()
        if root is None:
            return None, {}, frozenset()
        if not isinstance(root, yaml.MappingNode):
            raise ValueError("frontmatter must be a YAML mapping")
        loader._root_mapping = root
        data = loader.construct_document(root)
    finally:
        loader.dispose()
    if data is None:
        return None, {}, frozenset()
    if not isinstance(data, dict):
        raise ValueError("frontmatter must be a YAML mapping")
    return root, data, frozenset(loader._top_level_clip_keys)


def load_frontmatter_with_clip_keys(
    text: str,
    *,
    empty_value_as_list: bool = False,
) -> tuple[dict[str, Any], frozenset[str]]:
    """Parse YAML frontmatter and return top-level keys loaded from clip block scalars."""
    _, data, clip_keys = compose_frontmatter(text, empty_value_as_list=empty_value_as_list)
    return data, clip_keys


def load_frontmatter(text: str, *, empty_value_as_list: bool = False) -> dict[str, Any]:
    """Parse YAML frontmatter text into a dict using FrontmatterLoader."""
    _, data, _ = compose_frontmatter(text, empty_value_as_list=empty_value_as_list)
    return data


def _can_emit_clip_literal(value: str) -> bool:
    if not value or value.endswith("\n") or "\r" in value:
        return False
    emitter = yaml.emitter.Emitter(None, allow_unicode=True)
    return bool(emitter.analyze_scalar(value + "\n").allow_block)


def dump_frontmatter(
    mapping: Mapping[str, Any],
    *,
    clip_literal_keys: frozenset[str] = frozenset(),
) -> str:
    """Serialize a mapping to YAML frontmatter via yaml.safe_dump."""
    if not mapping:
        return ""
    if not clip_literal_keys:
        return yaml.safe_dump(
            dict(mapping),
            allow_unicode=True,
            sort_keys=False,
            default_flow_style=False,
            width=float("inf"),
        )
    prepared: dict[Any, Any] = {}
    for key, value in mapping.items():
        if (
            key in clip_literal_keys
            and isinstance(value, str)
            and _can_emit_clip_literal(value)
        ):
            prepared[key] = _LiteralBlockStr(value + "\n")
        else:
            prepared[key] = value
    return yaml.dump(
        prepared,
        Dumper=_ClipBlockSafeDumper,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
        width=float("inf"),
    )


class _QuotedStr(str):
    """Marker subclass instructing _StyledSafeDumper to emit a double-quoted scalar."""


class _LiteralBlockStr(str):
    """Marker subclass instructing _StyledSafeDumper to emit a literal block scalar."""


class _ClipBlockSafeDumper(yaml.SafeDumper):
    """SafeDumper subclass that only overrides explicit _LiteralBlockStr markers."""


class _StyledSafeDumper(yaml.SafeDumper):
    """SafeDumper subclass with 2-space list indentation and explicit string styles."""

    def increase_indent(self, flow: bool = False, indentless: bool = False):
        return super().increase_indent(flow, False)


def _represent_quoted_str(dumper: yaml.SafeDumper, data: _QuotedStr) -> yaml.ScalarNode:
    return dumper.represent_scalar("tag:yaml.org,2002:str", str(data), style='"')


def _represent_literal_block_str(
    dumper: yaml.SafeDumper, data: _LiteralBlockStr
) -> yaml.ScalarNode:
    return dumper.represent_scalar("tag:yaml.org,2002:str", str(data), style="|")


def _represent_list_empty_flow(dumper: yaml.SafeDumper, data: list[Any]) -> yaml.SequenceNode:
    return dumper.represent_sequence(
        "tag:yaml.org,2002:seq",
        data,
        flow_style=not data,
    )


_ClipBlockSafeDumper.add_representer(_LiteralBlockStr, _represent_literal_block_str)
_StyledSafeDumper.add_representer(_QuotedStr, _represent_quoted_str)
_StyledSafeDumper.add_representer(_LiteralBlockStr, _represent_literal_block_str)
_StyledSafeDumper.add_representer(list, _represent_list_empty_flow)


def _style_value(value: Any, *, quote_strings: bool, force_literal: bool = False) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        if force_literal or ("\n" in value and "\r" not in value and not value.endswith("\n")):
            if "\r" not in value:
                return _LiteralBlockStr(value)
            return _QuotedStr(value)
        if quote_strings:
            return _QuotedStr(value)
        return value
    if isinstance(value, list):
        return [_style_value(item, quote_strings=quote_strings) for item in value]
    if isinstance(value, dict):
        return {
            k: _style_value(v, quote_strings=quote_strings)
            for k, v in value.items()
        }
    return value


def dump_frontmatter_styled(
    mapping: Mapping[str, Any],
    *,
    quote_strings: bool = False,
    plain_keys: frozenset[str] = frozenset(),
    literal_keys: frozenset[str] = frozenset(),
) -> str:
    """Serialize a frontmatter mapping via PyYAML SafeDumper with compatibility styling.

    Preserves 2-space indented lists, inline ``[]`` for empty lists, literal ``|``
    blocks for multiline values, and optional double-quoting of string values so
    pinned fixtures and ``create_page`` outputs stay byte-identical without any
    hand-written YAML escaping.
    """
    if not mapping:
        return ""
    styled: dict[Any, Any] = {}
    for key, value in mapping.items():
        if key in plain_keys:
            styled[key] = value
        elif key in literal_keys and isinstance(value, str):
            styled[key] = _style_value(value, quote_strings=quote_strings, force_literal=True)
        else:
            styled[key] = _style_value(value, quote_strings=quote_strings)
    return yaml.dump(
        styled,
        Dumper=_StyledSafeDumper,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
        width=float("inf"),
    )


class _AliasSafeDumper(yaml.SafeDumper):
    """SafeDumper subclass that double-quotes alias strings while respecting flow_style."""


_AliasSafeDumper.add_representer(_QuotedStr, _represent_quoted_str)


def dump_alias_sequence(aliases: list[str], *, flow_style: bool) -> str:
    """Serialize an alias list via PyYAML in flow or block style without trailing newline."""
    dumped = yaml.dump(
        [_QuotedStr(item) for item in aliases],
        Dumper=_AliasSafeDumper,
        allow_unicode=True,
        default_flow_style=flow_style,
        width=float("inf"),
    )
    return dumped.rstrip("\r\n")


def yaml_comment_spans(text: str) -> list[tuple[int, int]]:
    """Return ``(start, end)`` character spans of YAML comments using scanner token gaps.

    Never relies on a hand-written quote scanner: comments are detected solely
    from `#` characters in text gaps between PyYAML scanner tokens (plus `#` on
    a block-scalar indicator header line).
    """
    tokens = list(yaml.scan(text, Loader=yaml.BaseLoader))
    spans: list[tuple[int, int]] = []

    def _collect_gap_comments(gap_start: int, gap_end: int) -> None:
        pos = gap_start
        while pos < gap_end:
            hash_idx = text.find("#", pos, gap_end)
            if hash_idx == -1:
                break
            nl = text.find("\n", hash_idx, gap_end)
            c_end = nl if nl != -1 else gap_end
            spans.append((hash_idx, c_end))
            pos = (nl + 1) if nl != -1 else gap_end

    prev = 0
    for tok in tokens:
        start = tok.start_mark.index
        end = tok.end_mark.index
        if start > prev:
            _collect_gap_comments(prev, start)
        if isinstance(tok, yaml.ScalarToken) and tok.style in ("|", ">"):
            nl = text.find("\n", start, end)
            header_end = nl if nl != -1 else end
            hash_idx = text.find("#", start, header_end)
            if hash_idx != -1:
                spans.append((hash_idx, header_end))
        if end > prev:
            prev = end
    if prev < len(text):
        _collect_gap_comments(prev, len(text))
    return spans


def span_has_yaml_comments(text: str, start: int, end: int) -> bool:
    """Return True if any YAML comment overlaps ``[start, end)`` in ``text``."""
    if start >= end:
        return False
    return any(cs < end and ce > start for cs, ce in yaml_comment_spans(text))


def span_has_yaml_anchor_or_alias(text: str, start: int, end: int) -> bool:
    """Return True if any YAML anchor or alias token overlaps ``[start, end)``."""
    if start >= end:
        return False
    for tok in yaml.scan(text, Loader=yaml.BaseLoader):
        if isinstance(tok, (yaml.AnchorToken, yaml.AliasToken)):
            if tok.start_mark.index < end and tok.end_mark.index > start:
                return True
    return False


def has_yaml_comments(fm_text: str) -> bool:
    """Return True if raw YAML frontmatter text contains any YAML comment."""
    return bool(yaml_comment_spans(fm_text))
