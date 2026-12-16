"""Unified PyYAML frontmatter codec.

Provides a custom SafeLoader that preserves ISO dates/timestamps and YAML-1.1
boolean-like words (yes/no/on/off/y/n) as strings while keeping true/false as
booleans, strips a leading UTF-8 BOM, and rejects duplicate or unhashable keys.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

import yaml

_BOOL_TRUE_FALSE_RE = re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$")


class FrontmatterLoader(yaml.SafeLoader):
    """PyYAML SafeLoader tailored for Markdown frontmatter and vault profiles.

    - Drops the implicit timestamp resolver so dates stay strings.
    - Restricts implicit booleans to true/false (any case) so YAML-1.1
      yes/no/on/off/y/n stay strings.
    - Rejects duplicate and unhashable mapping keys.
    - Drops one trailing newline from clip-chomped block scalars (``|`` / ``>``)
      to preserve v0.6 reading semantics while leaving keep (``|+``/``>+``),
      strip (``|-``/``>-``), plain, and quoted scalars untouched.
    """

    def __init__(self, stream: Any) -> None:
        super().__init__(stream)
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


# Deep-copy implicit resolvers so yaml.SafeLoader is never mutated globally.
FrontmatterLoader.yaml_implicit_resolvers = {
    first_char: [
        (tag, regexp)
        for tag, regexp in resolvers
        if tag not in ("tag:yaml.org,2002:timestamp", "tag:yaml.org,2002:bool")
    ]
    for first_char, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
for _ch in ("t", "T", "f", "F"):
    FrontmatterLoader.add_implicit_resolver(
        "tag:yaml.org,2002:bool",
        _BOOL_TRUE_FALSE_RE,
        [_ch],
    )


def _construct_frontmatter_str(loader: FrontmatterLoader, node: yaml.ScalarNode) -> str:
    value = loader.construct_scalar(node)
    if node.style in ("|", ">"):
        end_idx = node.end_mark.index
        if end_idx in loader._block_chomping and loader._block_chomping[end_idx] is None and value.endswith("\n"):
            loader._dropped_clip_ends.add(end_idx)
            return value[:-1]
    return value


def _construct_unique_mapping(
    loader: FrontmatterLoader,
    node: yaml.MappingNode,
    deep: bool = False,
) -> dict[Any, Any]:
    if not isinstance(node, yaml.MappingNode):
        raise yaml.constructor.ConstructorError(
            None,
            None,
            f"expected a mapping node, but found {node.id}",
            node.start_mark,
        )
    loader.flatten_mapping(node)
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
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
        mapping[key] = loader.construct_object(value_node, deep=deep)
        if (
            node is loader._root_mapping
            and isinstance(key, str)
            and isinstance(value_node, yaml.ScalarNode)
            and value_node.end_mark.index in loader._dropped_clip_ends
        ):
            loader._top_level_clip_keys.add(key)
    return mapping


FrontmatterLoader.add_constructor("tag:yaml.org,2002:str", _construct_frontmatter_str)
FrontmatterLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)


def load_frontmatter_with_clip_keys(text: str) -> tuple[dict[str, Any], frozenset[str]]:
    """Parse YAML frontmatter and return top-level keys loaded from clip block scalars."""
    if text.startswith("\ufeff"):
        text = text[1:]
    loader = FrontmatterLoader(text)
    try:
        root = loader.get_single_node()
        if root is None:
            return {}, frozenset()
        if isinstance(root, yaml.MappingNode):
            loader._root_mapping = root
        data = loader.construct_document(root)
    finally:
        loader.dispose()
    if data is None:
        return {}, frozenset()
    if not isinstance(data, dict):
        raise ValueError("frontmatter must be a YAML mapping")
    return data, frozenset(loader._top_level_clip_keys)


def load_frontmatter(text: str) -> dict[str, Any]:
    """Parse YAML frontmatter text into a dict using FrontmatterLoader."""
    data, _ = load_frontmatter_with_clip_keys(text)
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


def has_yaml_comments(fm_text: str) -> bool:
    """Return True if raw YAML frontmatter text contains any YAML comment."""
    block_indent: int | None = None
    for line in fm_text.splitlines():
        if block_indent is not None:
            if line == "" or (len(line) - len(line.lstrip(" ")) > block_indent):
                continue
            block_indent = None

        stripped = line.lstrip(" ")
        if not stripped:
            continue
        if stripped.startswith("#"):
            return True

        in_single = False
        in_double = False
        escaped = False
        for idx, ch in enumerate(line):
            if in_double:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_double = False
                continue
            if in_single:
                if ch == "'":
                    in_single = False
                continue
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == "#" and (idx == 0 or line[idx - 1] in (" ", "\t")):
                return True

        val = ""
        if ":" in line:
            _, rest = line.split(":", 1)
            val = rest.strip()
        elif stripped.startswith("- "):
            val = stripped[2:].strip()
        if val and val[0] in ("|", ">"):
            block_indent = len(line) - len(stripped)
    return False
