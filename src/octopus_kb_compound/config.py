from __future__ import annotations

import os
import tomllib
from pathlib import Path

from pydantic import BaseModel, ValidationError

from octopus_kb_compound.controls import (
    INVALID_SERVED_MODEL,
    endpoint_credential_error,
    format_validation_error,
    safe_diag,
)


DEFAULT_BASE_URL = "http://localhost:11434/v1"
DEFAULT_MODEL = "qwen2.5:7b-instruct"
DEFAULT_MAX_FILE_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_IMAGE_BYTES = 20 * 1024 * 1024
DEFAULT_MAX_TOTAL_IMAGE_BYTES = 200 * 1024 * 1024


class ConfigError(Exception):
    """Raised when `.octopus-kb/config.toml` is invalid."""


class IngestConfig(BaseModel):
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES
    max_image_bytes: int = DEFAULT_MAX_IMAGE_BYTES
    max_total_image_bytes: int = DEFAULT_MAX_TOTAL_IMAGE_BYTES


class Profile(BaseModel):
    base_url: str
    model: str
    api_key: str | None = None
    timeout: int = 60
    max_retries: int = 2

    def as_client_kwargs(self) -> dict:
        return {
            "base_url": self.base_url,
            "api_key": self.api_key,
            "default_model": self.model,
            "timeout": self.timeout,
            "max_retries": self.max_retries,
        }


class _ProfileConfig(BaseModel):
    base_url: str
    model: str
    api_key_env: str | None = None
    timeout: int = 60
    max_retries: int = 2


class Config:
    def __init__(
        self,
        default_profile: str,
        profiles: dict[str, _ProfileConfig],
        ingest: IngestConfig | None = None,
    ) -> None:
        self.default_profile = default_profile
        self.profiles = profiles
        self.ingest = ingest or IngestConfig()

    def resolve_profile(self, name: str | None = None) -> Profile:
        profile_name = name or self.default_profile
        raw = self.profiles.get(profile_name)
        if raw is None:
            raise ConfigError(f"Unknown LLM profile: {profile_name}")
        cred_err = endpoint_credential_error(raw.base_url)
        if cred_err is not None:
            raise ConfigError(f"LLM profile '{profile_name}' base_url {cred_err}")
        if raw.model.strip() == INVALID_SERVED_MODEL:
            raise ConfigError(f"LLM profile '{profile_name}' model must not be the invalid served model placeholder")
        api_key = os.environ.get(raw.api_key_env, "") if raw.api_key_env else ""
        return Profile(
            base_url=raw.base_url,
            model=raw.model,
            api_key=api_key or None,
            timeout=raw.timeout,
            max_retries=raw.max_retries,
        )


def load_config(vault_root: str | Path) -> Config:
    root = Path(vault_root)
    path = _find_config_path(root)
    if path is None:
        return Config(
            default_profile="default",
            profiles={
                "default": _ProfileConfig(
                    base_url=DEFAULT_BASE_URL,
                    model=DEFAULT_MODEL,
                )
            },
        )

    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid config.toml: {safe_diag(exc, limit=200)}") from None
    if data.get("version") != 1:
        raise ConfigError(f"Unsupported config version in {path}: {data.get('version')!r}")

    llm = data.get("llm") or {}
    if isinstance(llm, dict) and "text_f4" in llm:
        raise ConfigError("set text_f4 in OCTOPUS_KB_MODEL_POLICY")
    profiles_raw = llm.get("profiles") or {}
    profiles: dict[str, _ProfileConfig] = {}
    for name, value in profiles_raw.items():
        if isinstance(value, dict) and "text_f4" in value:
            raise ConfigError(f"LLM profile '{name}': set text_f4 in OCTOPUS_KB_MODEL_POLICY")
        try:
            cfg = _ProfileConfig.model_validate(value)
        except ValidationError as exc:
            raise ConfigError(f"Invalid LLM profile '{name}': {format_validation_error(exc)}") from None
        cred_err = endpoint_credential_error(cfg.base_url)
        if cred_err is not None:
            raise ConfigError(f"LLM profile '{name}' base_url {cred_err}")
        if cfg.model.strip() == INVALID_SERVED_MODEL:
            raise ConfigError(f"LLM profile '{name}' model must not be the invalid served model placeholder")
        profiles[name] = cfg
    default_profile = str(llm.get("default_profile") or "default")
    if not profiles:
        profiles = {
            "default": _ProfileConfig(base_url=DEFAULT_BASE_URL, model=DEFAULT_MODEL)
        }
        default_profile = "default"
    if default_profile not in profiles:
        raise ConfigError(f"Default LLM profile not found: {default_profile}")
    ingest_cfg = _parse_ingest_config(data.get("ingest"))
    return Config(default_profile=default_profile, profiles=profiles, ingest=ingest_cfg)


def _parse_ingest_config(raw: object) -> IngestConfig:
    if raw is None:
        return IngestConfig()
    if not isinstance(raw, dict):
        raise ConfigError("Invalid [ingest] section in config.toml: must be a table")
    kwargs: dict[str, int] = {}
    for key in ("max_file_bytes", "max_image_bytes", "max_total_image_bytes"):
        if key not in raw:
            continue
        limit = raw[key]
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ConfigError(f"Invalid ingest.{key}: must be a positive integer")
        kwargs[key] = limit
    return IngestConfig(**kwargs)


def _find_config_path(root: Path) -> Path | None:
    for candidate in (
        root / ".octopus-kb" / "config.toml",
        root / "config.toml",
    ):
        if candidate.exists():
            return candidate
    env_path = os.environ.get("OCTOPUS_KB_CONFIG")
    if env_path:
        path = Path(env_path)
        if not path.exists():
            raise ConfigError(f"OCTOPUS_KB_CONFIG does not exist: {path}")
        return path
    return None
