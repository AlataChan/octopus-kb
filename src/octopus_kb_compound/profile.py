from __future__ import annotations

from pathlib import Path

import yaml

from octopus_kb_compound.models import VaultProfile
from octopus_kb_compound.yamlcodec import load_frontmatter


PROFILE_FILENAMES = (".octopus-kb.yml", ".octopus-kb.yaml")


class ProfileError(ValueError):
    """Raised when a vault profile (.octopus-kb.yml/.yaml) cannot be parsed."""


def load_vault_profile(root: str | Path) -> VaultProfile:
    root_path = Path(root)
    for filename in PROFILE_FILENAMES:
        path = root_path / filename
        if not path.exists():
            continue
        raw = path.read_text(encoding="utf-8", errors="replace")
        try:
            data = _parse_profile_text(raw)
        except (yaml.YAMLError, ValueError) as exc:
            raise ProfileError(
                f"Invalid vault profile {path.name}: {exc}. "
                "Quote glob patterns that start with '*' (for example, '\"*.md\"')."
            ) from exc
        return VaultProfile(
            schema=_as_optional_str(data.get("schema")),
            index=_as_optional_str(data.get("index")),
            exclude_globs=_as_str_list(data.get("exclude_globs")),
        )
    return VaultProfile()


def _parse_profile_text(text: str) -> dict[str, object]:
    return load_frontmatter(text)


def _as_optional_str(value: object) -> str | None:
    if isinstance(value, str) and value:
        return value
    return None


def _as_str_list(value: object) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value]
    return []
